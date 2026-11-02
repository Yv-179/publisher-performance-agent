"""Generate the mock publisher metrics dataset (20 publishers x 21 days).

Run from the repo root: python scripts/generate_data.py

The CSV is committed, so the demo and the tests never depend on re-running this.
All publisher and account manager names are invented.
"""

import csv
import random
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

SEED = 3  # Picked so noise doesn't blur the scenarios that tests/test_data.py checks.
START_DATE = date(2026, 10, 12)  # A Monday, so 21 days are exactly 3 Mon-Sun weeks.
NUM_DAYS = 21
OUTPUT_PATH = Path(__file__).resolve().parent.parent / "data" / "publisher_metrics.csv"

FIELDS = [
    "date",
    "publisher_id",
    "publisher_name",
    "account_manager",
    "ad_requests",
    "impressions",
    "revenue_usd",
    "ecpm",
    "fill_rate",
]

DROP_AND_SPIKE_START = date(2026, 10, 29)  # Thursday of the last week.
FILL_DECLINE_START = date(2026, 10, 19)  # Monday, so the decline covers the last 14 days.
NEW_PUBLISHER_START = date(2026, 10, 28)  # Leaves 5 days of data.
MISSING_DAY = date(2026, 10, 27)

# Traffic dips on weekends. Comparing full weeks cancels this out.
WEEKDAY_TRAFFIC = (1.0, 1.0, 1.0, 1.0, 0.98, 0.88, 0.85)  # Monday to Sunday.


@dataclass(frozen=True)
class Publisher:
    publisher_id: str
    name: str
    account_manager: str
    base_requests: int
    base_fill: float
    base_ecpm: float
    scenario: str = "stable"


PUBLISHERS = [
    Publisher("pub_001", "Bluepine Gazette", "Dana Kessler", 2_400_000, 0.72, 1.85),
    Publisher("pub_002", "Harborline News", "Dana Kessler", 1_800_000, 0.68, 1.40),
    Publisher("pub_003", "Cobalt Gaming Hub", "Dana Kessler", 3_200_000, 0.76, 2.10, "revenue_drop"),
    Publisher("pub_004", "Maple & Thyme Recipes", "Dana Kessler", 950_000, 0.70, 1.25),
    Publisher("pub_005", "Quartzfield Tech", "Dana Kessler", 1_300_000, 0.81, 2.65),
    Publisher("pub_006", "Driftwood Travel", "Dana Kessler", 780_000, 0.66, 1.95, "missing_day"),
    Publisher("pub_007", "Lumen Sports Wire", "Dana Kessler", 4_100_000, 0.74, 1.10),
    Publisher("pub_008", "Tallgrass Weather", "Omer Tal", 5_200_000, 0.79, 0.72),
    Publisher("pub_009", "Copperleaf Finance", "Omer Tal", 640_000, 0.63, 3.40, "spike"),
    Publisher("pub_010", "Ember Trail Outdoors", "Omer Tal", 420_000, 0.69, 1.60),
    Publisher("pub_011", "Silverbirch Parenting", "Omer Tal", 1_100_000, 0.71, 1.35),
    Publisher("pub_012", "Kestrel Auto Review", "Omer Tal", 530_000, 0.65, 2.20, "new_publisher"),
    Publisher("pub_013", "Foxglove Health Notes", "Omer Tal", 890_000, 0.77, 2.85),
    Publisher("pub_014", "Ironbark Puzzle Games", "Omer Tal", 2_900_000, 0.83, 0.88),
    Publisher("pub_015", "Saltmarsh Local", "Noa Regev", 360_000, 0.58, 0.95),
    Publisher("pub_016", "Juniper Style Mag", "Noa Regev", 1_500_000, 0.78, 1.75, "fill_decline"),
    Publisher("pub_017", "Redwillow Streaming", "Noa Regev", 3_700_000, 0.75, 2.30),
    Publisher("pub_018", "Stonecrest Education", "Noa Regev", 670_000, 0.67, 1.45),
    Publisher("pub_019", "Wrenfield Home & Garden", "Noa Regev", 1_050_000, 0.73, 1.55),
    Publisher("pub_020", "Pebblecove Kids", "Noa Regev", 810_000, 0.62, 1.15),
]


def has_data(publisher, day):
    if publisher.scenario == "new_publisher":
        return day >= NEW_PUBLISHER_START
    if publisher.scenario == "missing_day":
        return day != MISSING_DAY
    return True


def scenario_multipliers(scenario, day):
    """Return the (requests, fill, ecpm) multipliers for a scenario on a given day."""
    if scenario == "revenue_drop" and day >= DROP_AND_SPIKE_START:
        return 1.0, 0.80, 0.75  # Demand problem: traffic holds, fill and eCPM fall (0.8 * 0.75 = 0.6).
    if scenario == "spike" and day >= DROP_AND_SPIKE_START:
        return 2.40, 1.0, 0.92  # Traffic surge, with eCPM slightly diluted.
    if scenario == "fill_decline" and day >= FILL_DECLINE_START:
        days_in = (day - FILL_DECLINE_START).days + 1
        return 1.0, 1 - 0.17 * days_in / 14, 1.0
    return 1.0, 1.0, 1.0


def build_row(publisher, day, rng):
    requests_factor, fill_factor, ecpm_factor = scenario_multipliers(publisher.scenario, day)

    ad_requests = round(
        publisher.base_requests * WEEKDAY_TRAFFIC[day.weekday()] * requests_factor * rng.gauss(1, 0.03)
    )
    fill = min(publisher.base_fill * fill_factor + rng.gauss(0, 0.008), 1.0)
    ecpm = publisher.base_ecpm * ecpm_factor * rng.gauss(1, 0.03)

    impressions = round(ad_requests * fill)
    revenue = round(impressions * ecpm / 1000, 2)

    return {
        "date": day.isoformat(),
        "publisher_id": publisher.publisher_id,
        "publisher_name": publisher.name,
        "account_manager": publisher.account_manager,
        "ad_requests": ad_requests,
        "impressions": impressions,
        "revenue_usd": revenue,
        # Recomputed from the rounded values so every row is internally consistent.
        "ecpm": round(revenue / impressions * 1000, 4),
        "fill_rate": round(impressions / ad_requests, 4),
    }


def generate_rows():
    days = [START_DATE + timedelta(days=offset) for offset in range(NUM_DAYS)]
    rows = []
    for publisher in PUBLISHERS:
        # One generator per publisher, so editing one publisher never reshuffles the others.
        rng = random.Random(f"{SEED}-{publisher.publisher_id}")
        rows.extend(build_row(publisher, day, rng) for day in days if has_data(publisher, day))
    rows.sort(key=lambda row: (row["date"], row["publisher_id"]))
    return rows


def main():
    rows = generate_rows()
    OUTPUT_PATH.parent.mkdir(exist_ok=True)
    with OUTPUT_PATH.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} rows to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
