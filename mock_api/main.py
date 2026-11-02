"""Mock publisher metrics API: serves the committed CSV behind an API key."""

import csv
import os
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query

CSV_PATH = Path(os.getenv("METRICS_CSV", Path(__file__).resolve().parent.parent / "data" / "publisher_metrics.csv"))
API_KEY = os.getenv("MOCK_API_KEY", "demo-key")

INT_FIELDS = ("ad_requests", "impressions")
FLOAT_FIELDS = ("revenue_usd", "ecpm", "fill_rate")

app = FastAPI(title="Mock Publisher Metrics API")


def load_rows():
    with CSV_PATH.open(newline="") as source:
        rows = list(csv.DictReader(source))
    for row in rows:
        for field in INT_FIELDS:
            row[field] = int(row[field])
        for field in FLOAT_FIELDS:
            row[field] = float(row[field])
    return rows


ROWS = load_rows()


def require_api_key(x_api_key: str | None = Header(default=None)):
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="invalid or missing API key")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/metrics", dependencies=[Depends(require_api_key)])
def metrics(
    start: date | None = None,
    end: date | None = None,
    simulate_error: int | None = Query(default=None, description="Set to 429 or 500 to force that error"),
):
    if simulate_error in (429, 500):
        headers = {"Retry-After": "1"} if simulate_error == 429 else None
        raise HTTPException(status_code=simulate_error, detail="simulated error", headers=headers)
    selected = [
        r for r in ROWS
        if (start is None or r["date"] >= start.isoformat()) and (end is None or r["date"] <= end.isoformat())
    ]
    return {"count": len(selected), "rows": selected}
