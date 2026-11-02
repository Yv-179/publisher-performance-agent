"""SQLite state for the weekly run. One row per (week, account manager) gives at-most-once sending."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS claims (
    week_end TEXT NOT NULL,
    account_manager TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'claimed',
    source TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL,
    claimed_at TEXT NOT NULL,
    approved_at TEXT,
    PRIMARY KEY (week_end, account_manager)
)
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute(SCHEMA)

    @contextmanager
    def connect(self):
        # One connection per call keeps this safe under FastAPI's thread pool. The with-block commits or rolls back.
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def claimed(self, week_end):
        """Account managers whose message for this week was already handed out."""
        with self.connect() as db:
            rows = db.execute("SELECT account_manager FROM claims WHERE week_end = ?", (week_end.isoformat(),))
            return {row["account_manager"] for row in rows}

    def claim(self, week_end, account_manager, source, input_tokens, output_tokens, cost_usd):
        """Return True if this call won the claim. False means another run holds it, so the caller must not send.

        A claim is never released. If the send fails after this, the row stays and the failure is alerted, because
        resending could post the same message twice.
        """
        with self.connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO claims"
                " (week_end, account_manager, source, input_tokens, output_tokens, cost_usd, claimed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (week_end.isoformat(), account_manager, source, input_tokens, output_tokens, cost_usd, now()),
            )
            return cursor.rowcount == 1

    def approve(self, week_end, account_manager):
        """Record the approval and return the row, or None if nothing was claimed. Repeating it changes nothing."""
        key = (week_end.isoformat(), account_manager)
        with self.connect() as db:
            db.execute(
                "UPDATE claims SET status = 'approved', approved_at = COALESCE(approved_at, ?)"
                " WHERE week_end = ? AND account_manager = ?",
                (now(), *key),
            )
            row = db.execute("SELECT * FROM claims WHERE week_end = ? AND account_manager = ?", key).fetchone()
        return dict(row) if row else None

    def runs(self):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM claims ORDER BY week_end DESC, account_manager")
            return [dict(row) for row in rows]
