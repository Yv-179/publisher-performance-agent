"""Weekly publisher metrics and anomaly flags. All numbers are computed here, never by the LLM."""

import tomllib
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

THRESHOLDS_PATH = Path(__file__).resolve().parent / "thresholds.toml"
METRICS = ("revenue_per_day", "requests_per_day", "fill_rate", "ecpm")
ONE_WEEK = timedelta(days=7)


@dataclass(frozen=True)
class Thresholds:
    min_days_for_comparison: int
    recent_days: int
    min_recent_days: int
    revenue_drop_wow: float
    revenue_drop_recent: float
    revenue_spike_wow: float
    revenue_spike_recent: float
    trend_metrics: list[str]
    trend_min_weekly_decline: float
    trend_cumulative_decline: float


@dataclass(frozen=True)
class Window:
    """Metrics for a set of days. Per-day values use available days, so a missing day can't fake a drop."""

    days: int
    revenue_per_day: float | None
    requests_per_day: float | None
    fill_rate: float | None
    ecpm: float | None


@dataclass(frozen=True)
class Flag:
    code: str  # revenue_drop, revenue_spike, gradual_decline or data_gap.
    metric: str | None = None
    basis: str | None = None  # week_over_week, recent_days or two_weeks.
    change: float | None = None


@dataclass(frozen=True)
class PublisherReport:
    publisher_id: str
    publisher_name: str
    account_manager: str
    status: str  # ok or insufficient_data.
    current: Window
    previous: Window
    two_weeks_ago: Window
    wow: dict[str, float | None] | None
    recent: dict[str, float | None] | None
    missing_dates: list[str]
    flags: list[Flag]


def load_thresholds(path=THRESHOLDS_PATH):
    with Path(path).open("rb") as source:
        return Thresholds(**tomllib.load(source))


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def relative_change(current, previous):
    if current is None or not previous:
        return None
    return current / previous - 1


def summarize(rows):
    # Fill rate and eCPM come from totals, because averaging daily ratios ignores daily volume.
    days = len(rows)
    revenue = sum(r["revenue_usd"] for r in rows)
    requests = sum(r["ad_requests"] for r in rows)
    impressions = sum(r["impressions"] for r in rows)
    return Window(
        days=days,
        revenue_per_day=ratio(revenue, days),
        requests_per_day=ratio(requests, days),
        fill_rate=ratio(impressions, requests),
        ecpm=ratio(revenue * 1000, impressions),
    )


def compare(current, previous):
    return {metric: relative_change(getattr(current, metric), getattr(previous, metric)) for metric in METRICS}


def week_days(week_end):
    return [week_end - timedelta(days=offset) for offset in range(7)]


def week_window(by_date, week_end):
    return summarize([by_date[day] for day in week_days(week_end) if day in by_date])


def recent_comparison(by_date, week_end, thresholds):
    # Only days present in both weeks count, so a missing weekend day can't skew the weekday mix.
    last_days = [week_end - timedelta(days=offset) for offset in range(thresholds.recent_days)]
    paired = [day for day in last_days if day in by_date and day - ONE_WEEK in by_date]
    if len(paired) < thresholds.min_recent_days:
        return None
    return compare(summarize([by_date[day] for day in paired]), summarize([by_date[day - ONE_WEEK] for day in paired]))


def revenue_flags(wow, recent, thresholds):
    # One flag per direction, preferring the recent view because it shows the full size of a mid-week change.
    recent_change = recent["revenue_per_day"] if recent else None
    wow_change = wow["revenue_per_day"]
    flags = []

    if recent_change is not None and recent_change <= -thresholds.revenue_drop_recent:
        flags.append(Flag("revenue_drop", "revenue_per_day", "recent_days", recent_change))
    elif wow_change is not None and wow_change <= -thresholds.revenue_drop_wow:
        flags.append(Flag("revenue_drop", "revenue_per_day", "week_over_week", wow_change))

    if recent_change is not None and recent_change >= thresholds.revenue_spike_recent:
        flags.append(Flag("revenue_spike", "revenue_per_day", "recent_days", recent_change))
    elif wow_change is not None and wow_change >= thresholds.revenue_spike_wow:
        flags.append(Flag("revenue_spike", "revenue_per_day", "week_over_week", wow_change))

    return flags


def trend_flags(current, previous, two_weeks_ago, thresholds):
    if two_weeks_ago.days < thresholds.min_days_for_comparison:
        return []
    flags = []
    for metric in thresholds.trend_metrics:
        older, middle, latest = (getattr(window, metric) for window in (two_weeks_ago, previous, current))
        changes = relative_change(middle, older), relative_change(latest, middle), relative_change(latest, older)
        if None in changes:
            continue
        first_week, second_week, total = changes
        if (
            first_week <= -thresholds.trend_min_weekly_decline
            and second_week <= -thresholds.trend_min_weekly_decline
            and total <= -thresholds.trend_cumulative_decline
        ):
            flags.append(Flag("gradual_decline", metric, "two_weeks", total))
    return flags


def analyze_publisher(rows, week_end, thresholds):
    by_date = {date.fromisoformat(r["date"]): r for r in rows}
    first_seen = min(by_date)

    current = week_window(by_date, week_end)
    previous = week_window(by_date, week_end - ONE_WEEK)
    two_weeks_ago = week_window(by_date, week_end - 2 * ONE_WEEK)

    # Days before a publisher's first row aren't missing: it simply hadn't started yet.
    missing = sorted(day for day in week_days(week_end) if day >= first_seen and day not in by_date)
    flags = [Flag("data_gap")] if missing else []

    sufficient = min(current.days, previous.days) >= thresholds.min_days_for_comparison
    wow = compare(current, previous) if sufficient else None
    recent = recent_comparison(by_date, week_end, thresholds) if sufficient else None
    if sufficient:
        flags += revenue_flags(wow, recent, thresholds)
        flags += trend_flags(current, previous, two_weeks_ago, thresholds)

    latest_row = rows[-1]
    return PublisherReport(
        publisher_id=latest_row["publisher_id"],
        publisher_name=latest_row["publisher_name"],
        account_manager=latest_row["account_manager"],
        status="ok" if sufficient else "insufficient_data",
        current=current,
        previous=previous,
        two_weeks_ago=two_weeks_ago,
        wow=wow,
        recent=recent,
        missing_dates=[day.isoformat() for day in missing],
        flags=flags,
    )


def analyze(rows, week_end, thresholds=None):
    """Return one report per publisher for the 7 days ending on week_end."""
    thresholds = thresholds or load_thresholds()
    by_publisher = defaultdict(list)
    for row in sorted(rows, key=lambda r: r["date"]):
        if row["date"] <= week_end.isoformat():
            by_publisher[row["publisher_id"]].append(row)
    return [analyze_publisher(by_publisher[pid], week_end, thresholds) for pid in sorted(by_publisher)]
