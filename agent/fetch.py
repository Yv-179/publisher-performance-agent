"""Fetch metric rows from the publisher metrics API. Retries only what can succeed on a retry."""

import logging
import os
import time

import httpx

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 4
BASE_DELAY_SECONDS = 1.0
MAX_DELAY_SECONDS = 30.0  # Cap on any wait, so a bad Retry-After can't hang a run.


class FetchError(Exception):
    """The rows could not be fetched. The message says why and is safe to show in an alert."""


def make_client(base_url=None, api_key=None):
    return httpx.Client(
        base_url=base_url or os.getenv("MOCK_API_URL", "http://localhost:8000"),
        headers={"X-API-Key": api_key or os.getenv("MOCK_API_KEY", "demo-key")},
        timeout=10,
    )


def delay_before_retry(attempt, base_delay, retry_after=None):
    """Seconds to wait after failed attempt number `attempt` (1-based). Retry-After wins over our own backoff."""
    try:
        wanted = float(retry_after)  # Only the seconds form is handled. An HTTP date falls back to backoff.
    except (TypeError, ValueError):
        wanted = base_delay * 2 ** (attempt - 1)
    return min(max(wanted, 0.0), MAX_DELAY_SECONDS)


def parse_rows(response):
    try:
        return response.json()["rows"]
    except (ValueError, KeyError, TypeError):
        raise FetchError("metrics API returned a body without rows") from None


def fetch_rows(client, start, end, max_attempts=MAX_ATTEMPTS, base_delay=BASE_DELAY_SECONDS, sleep=time.sleep):
    """GET /metrics for start..end (inclusive). Retries 429, 5xx and connection errors with exponential backoff."""
    params = {"start": start.isoformat(), "end": end.isoformat()}
    for attempt in range(1, max_attempts + 1):
        retry_after = None
        try:
            response = client.get("/metrics", params=params)
        except httpx.TransportError as error:
            reason = type(error).__name__
        else:
            if response.status_code == 200:
                return parse_rows(response)
            reason = f"HTTP {response.status_code}"
            if response.status_code != 429 and response.status_code < 500:
                # A wrong API key or a bad request will fail the same way again.
                raise FetchError(f"metrics API returned {reason}, not retrying")
            retry_after = response.headers.get("Retry-After")

        if attempt == max_attempts:
            raise FetchError(f"metrics API failed after {max_attempts} attempts, last error: {reason}")
        delay = delay_before_retry(attempt, base_delay, retry_after)
        logger.warning("fetch_retry attempt=%d reason=%s wait_seconds=%.1f", attempt, reason, delay)
        sleep(delay)
