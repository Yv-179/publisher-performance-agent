"""Agent service. n8n calls POST /run on a schedule, sends what it gets back to Slack, then reports approvals."""

import logging
import os
from datetime import date, timedelta

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel

from agent.analytics import analyze
from agent.fetch import FetchError, fetch_rows, make_client
from agent.llm import MODEL, generate_all
from agent.store import Store
from agent.summary import facts_by_account_manager, render_message

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)

HISTORY_DAYS = 21  # Three Monday-Sunday weeks, because the analytics compares against the two weeks before.

app = FastAPI(title="Publisher Performance Agent")


class Approval(BaseModel):
    week_end: date
    account_manager: str


def get_store():
    return Store(os.getenv("AGENT_DB", "agent.db"))


def get_http_client():
    with make_client() as client:
        yield client


def get_llm_client():
    return None  # generate_all builds the real Anthropic client when it gets None. Tests override this.


def get_today():
    # The mock data is a fixed window, so the demo pins the date. Without AS_OF_DATE this is the real clock.
    as_of = os.getenv("AS_OF_DATE")
    return date.fromisoformat(as_of) if as_of else date.today()


def last_complete_week_end(today):
    """The Sunday that ended the latest complete Monday-Sunday week. A week that ends today isn't complete yet."""
    return today - timedelta(days=today.weekday() + 1)


def slack_channel(account_manager):
    return "#am-" + account_manager.lower().replace(" ", "-")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/run")
def run(store=Depends(get_store), http=Depends(get_http_client), llm=Depends(get_llm_client), today=Depends(get_today)):
    """One message per account manager that hasn't been claimed for the last complete week. Empty on a repeat run."""
    week_end = last_complete_week_end(today)
    start = week_end - timedelta(days=HISTORY_DAYS - 1)
    try:
        rows = fetch_rows(http, start, week_end)
    except FetchError as error:
        logger.error("run_failed week_end=%s reason=%s", week_end, error)
        raise HTTPException(status_code=502, detail=str(error)) from error
    if not rows:
        # Nothing to send looks the same as success to the caller, so an empty answer from the API has to fail.
        raise HTTPException(status_code=502, detail=f"metrics API returned no rows for {start} to {week_end}")

    all_facts = facts_by_account_manager(analyze(rows, week_end), week_end)
    claimed = store.claimed(week_end)
    pending = [facts for facts in all_facts if facts["account_manager"] not in claimed]

    items = []
    if pending:
        # Claim only after the summaries exist and before returning them, so n8n sends each message at most once.
        for facts, result in zip(pending, generate_all(pending, llm)):
            usage = result.usage
            if store.claim(week_end, result.account_manager, result.source,
                           usage.input_tokens, usage.output_tokens, usage.cost_usd(MODEL)):
                items.append({
                    "week_end": week_end.isoformat(),
                    "account_manager": result.account_manager,
                    "slack_channel": slack_channel(result.account_manager),
                    "message": render_message(result.summary, facts, result.source),
                    "source": result.source,
                })
    logger.info("run week_end=%s offered=%d already_claimed=%d", week_end, len(items), len(claimed))
    return items


@app.post("/approvals")
def approve(approval: Approval, store=Depends(get_store)):
    row = store.approve(approval.week_end, approval.account_manager)
    if row is None:
        raise HTTPException(status_code=404, detail="no message was claimed for that week and account manager")
    logger.info("approved week_end=%s account_manager=%s", approval.week_end, approval.account_manager)
    return row


@app.get("/runs")
def runs(store=Depends(get_store)):
    return store.runs()
