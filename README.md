# Publisher Performance Agent

Every Monday, each account manager (AM) gets a short Slack summary of their publishers: what changed, which publisher to look at first, and a suggested next step for each flagged one. Code does all the math, Claude writes the text, a validator checks every number, and the AM approves the message before it counts as final.

This is a concept demo. All publishers, people and metrics are invented.

## The result

A real message from a run on the mock data, for `#am-dana-kessler`. n8n adds the approval link when it posts it:

> **Weekly publisher summary, week ending 2026-11-01**
>
> Look at Cobalt Gaming Hub first, since its revenue has dropped sharply in the most recent days while its traffic has held steady.
>
> **Cobalt Gaming Hub**
>
> Cobalt Gaming Hub revenue per day is -40.7% on the most recent days compared with the same days last week. Traffic is steady, but fill rate and eCPM have fallen in the same period.
>
> Suggested: Check demand partner and bid activity for Cobalt Gaming Hub over the last few days, since steady traffic with falling fill rate and eCPM points to demand rather than the audience.
>
> **Driftwood Travel**
>
> Driftwood Travel has no performance change to report, and revenue per day is +4.2% on the most recent days compared with the same days last week. Data is missing for 2026-10-27, so this week has six days of data instead of seven.
>
> Suggested: Confirm with the reporting team why data is missing for 2026-10-27 for Driftwood Travel and whether that day can be backfilled.
>
> Stable (5): Bluepine Gazette, Harborline News, Maple & Thyme Recipes, Quartzfield Tech, Lumen Sports Wire
>
> :white_check_mark: Approve this summary

The mock data has 20 publishers over 21 days, with these scenarios built in. The analytics finds all of them and flags nothing in the 15 stable publishers:

| Publisher | Scenario in the data | What the analytics reports |
| --- | --- | --- |
| Cobalt Gaming Hub | Revenue drops about 40% from mid-week | `revenue_drop`: -40.7% on recent days (only -21.3% week over week) |
| Copperleaf Finance | Strong revenue spike from mid-week | `revenue_spike`: +110.0% on recent days (+60.0% week over week) |
| Juniper Style Mag | Fill rate declines over two weeks | `gradual_decline`: fill rate -13.7%, revenue -13.4% over two weeks |
| Driftwood Travel | One missing day | `data_gap`: revenue per day is really -0.4% (raw weekly sums would show -14.6%) |
| Kestrel Auto Review | New publisher with 5 days of data | `insufficient_data`: no judgment on performance |

## The business problem

Customer Success AMs write weekly publisher summaries by hand. That's time spent pulling numbers, comparing weeks and working out what matters, rather than talking to publishers. Doing this by eye can also miss the problems that are hardest to see: a decline that never looks bad in any single week, or a mid-week drop diluted by the good days before it.

The goal is for an AM to start Monday with a list of what to act on, while staying accountable for what the summary says.

## Architecture

```mermaid
flowchart TB
    subgraph n8n["n8n: orchestration"]
        trigger["Monday 08:00 or Run now"]
        perAm["One sub-workflow per AM"]
        wait["Post to Slack, wait for the approval link"]
        alert["Failure alert"]
    end

    subgraph agent["agent: all the logic"]
        fetch["Fetch metrics, retry with backoff"]
        analytics["Analytics and flags (thresholds.toml)"]
        llm["Claude writes the summary"]
        validate{"Numbers valid?"}
        template["Fixed template"]
        store[("SQLite: claims, approvals, cost")]
    end

    mock["mock-api (FastAPI): daily metrics behind an API key"]
    claude["Claude API"]
    slack["Slack: one channel per AM, one for alerts"]

    trigger -- "POST /run" --> fetch
    fetch <--> mock
    fetch --> analytics --> llm
    llm <--> claude
    llm --> validate
    validate -- "no, retry once" --> llm
    validate -- "still no" --> template
    validate -- "yes" --> store
    template --> store
    store -- "one message per unclaimed AM" --> perAm
    perAm --> wait
    wait <--> slack
    wait -- "POST /approvals" --> store
    trigger -. "run failed" .-> alert
    wait -. "send failed" .-> alert
    alert --> slack
```

| Path | What it holds |
| --- | --- |
| `mock_api/main.py` | Mock metrics API: API key in a header, `simulate_error` for 429 and 500 |
| `agent/fetch.py` | Fetch with retries |
| `agent/analytics.py`, `agent/thresholds.toml` | Weekly metrics and flags, with thresholds in config |
| `agent/summary.py` | Facts for the LLM, output schema, validator, template fallback, message rendering |
| `agent/llm.py` | Prompt, Claude call, retry, token and cost logging |
| `agent/store.py` | SQLite claims and approvals |
| `agent/main.py` | `POST /run`, `POST /approvals`, `GET /runs`, `GET /health` |
| `n8n/*.json` | The two workflows, imported and published automatically on startup |
| `scripts/generate_data.py`, `data/` | Mock data generator and the committed dataset |
| `evals/run_evals.py`, `evals/results/` | Paid evals of the LLM step and their saved runs |

## Run it

You need Docker and an Anthropic API key. Create a `.env` file in the repo root:

```
ANTHROPIC_API_KEY=your-key
SLACK_BOT_TOKEN=your-bot-token
```

Then start everything:

```bash
docker compose up -d --build
```

**Note:** the mock data is a fixed window ending 2026-11-01, so compose pins the agent's date with `AS_OF_DATE` (2026-11-02 by default) and the demo gives the same result on any day. Without that variable the agent uses the system clock.

### Without Slack

Slack is only needed for delivery, so you can leave `SLACK_BOT_TOKEN` empty. This call returns the messages as JSON:

```bash
curl -s -X POST localhost:8001/run
```

Then see the status, token usage and cost per AM:

```bash
curl -s localhost:8001/runs
```

The key has to be set: with no key, `POST /run` fails with a 500 and claims nothing. With an invalid key, or when the Claude API is down, the run still completes, and every message comes from the fixed template and says so.

### With Slack

1. Create a Slack app with the `chat:write` bot scope and put its token in `.env`.
2. Create `#am-dana-kessler`, `#am-noa-regev`, `#am-omer-tal` and `#publisher-alerts`, and invite the bot to each.
3. Open http://localhost:5678 and create the local n8n owner account the first time.
4. Open the workflow "Publisher weekly run" and press "Execute workflow".
5. Click the approval link in one channel. `GET /runs` now shows that AM as `approved` while the others stay `claimed`.

The workflow also runs by itself every Monday at 08:00, Asia/Jerusalem time. With the date pinned it sees the same week each time, so it sends nothing once that week is claimed. The approval link points at localhost, so it only works on the machine running n8n.

### Try the failure paths

A second run sends nothing, because every AM is already claimed for that week. To start over:

```bash
docker compose rm -sf agent
docker volume rm publisher-performance-agent_agent_data
docker compose up -d agent
```

To see the error alert, stop the agent, run the workflow again and check `#publisher-alerts`. Bring it back with `docker compose start agent`:

```bash
docker compose stop agent
```

To force an error from the metrics API:

```bash
curl -i -H 'X-API-Key: demo-key' 'localhost:8000/metrics?simulate_error=429'
```

### Tests

```bash
pip install -r requirements.txt
pytest
```

120 tests, with no API key needed and no paid calls.

## Key design decisions

**Why it's called an agent, and why it isn't really one.** This is a workflow with one LLM step. The steps are known in advance and the output reaches a person who acts on it, so a model-driven loop would add cost and new ways to fail with no benefit today. Tool use is a V2 idea, for when there's a question the fixed steps can't answer.

**Code calculates, the LLM writes.** The model receives numbers as pre-formatted strings such as `-40.7%` and is told to copy them. It never computes anything. The list of stable publishers is also added by code, so the model can't drop one.

**Every summary is validated before it can be sent.** Every number must exist in that publisher's facts, including its sign and symbol. Every flagged publisher needs a note and a suggested action. On failure the model gets one retry with the errors. After that, or if the API is down, a deterministic template takes over and the message says it did. So an LLM failure never stops an AM's message, it only makes it plainer.

**Plain week-over-week comparison misses the real scenarios.** I measured this in the data before choosing the rules:

- Daily averages over the days available, not weekly sums. One missing day looks like a -14.6% drop in sums and is -0.4% in daily averages.
- A recent-days view against the same weekdays last week. A drop that starts on Thursday is -21.3% week over week but -40.7% on the affected days.
- A trend rule: two weekly declines in a row plus a cumulative threshold. Fill rate goes 78.0%, 73.9%, 67.4%, which is -5.3% and then -8.8%, or -13.7% in total.
- A new publisher is "insufficient data", not an anomaly.
- Fill rate and eCPM come from weekly totals, because averaging daily ratios ignores daily volume.

**At-most-once sending.** The agent claims `(week_end, account_manager)` in SQLite before handing a message to n8n, and a claim is never released. If the Slack send then fails, an alert carries the full text so someone can post it by hand. I prefer that to a resend, because for a message like this a duplicate erodes trust, while a missing one gets noticed and fixed by a person.

**n8n owns the schedule, Slack, approval and alerts, and no business logic.** Everything testable lives in Python. Three things I learned while building them shaped the workflows:

- A Wait inside a Loop is sequential, so the second AM got nothing until the first approved. Each AM now gets a separate sub-workflow execution (Execute Workflow with `mode: each`, without waiting for the sub-workflow).
- Slack's "Send and Wait" buttons need a public HTTPS URL, so the message carries a plain link to n8n's resume URL instead. That keeps the demo on localhost.
- n8n doesn't fire error workflows for manual runs, so failures are red branches on the canvas that post to the alerts channel.

**Claude Haiku 5.5 at low effort.** This is short writing from given facts, and in the evals it passed every hard check at about $0.0015 per run. Sonnet 5.5 writes cleaner sentences, so this is a judgment call rather than a clear win. The [Evals](#evals) section has the numbers.

**Failures stay loud.** The fetch retries 429, 5xx and connection errors up to 4 attempts with exponential backoff, and respects `Retry-After`. It doesn't retry a wrong API key, because that fails the same way every time. An empty answer from the metrics API is an error, so "no data" can't look like a quiet success. Secrets live only in `.env`.

## What I deliberately didn't build

| Not built | Why |
| --- | --- |
| Agent loop with tools | The steps are fixed, so it adds cost and risk with no benefit yet |
| Real data source | A mock API with the same shape shows the design |
| Editing or rejecting a summary | Approval is all the demo needs, and the real flow should come from talking to the AMs |
| Anything downstream of approval | Approval only records a status. What should happen next is a question for the CS team |
| Slack interactive buttons | They need a public URL and a Slack app backend, for little gain in a demo |
| Automatic resend after a failed send | It risks a duplicate. A person posts the text from the alert |
| Authentication on the agent API | It runs locally. A real deployment needs it |
| A dashboard | `GET /runs` and the n8n executions list cover the demo |

## V2 ideas

- Slack buttons with edit-before-approve, and tracking what AMs change, since that's the best signal for improving the prompt.
- A reminder when an AM hasn't approved. Today the wait has no time limit.
- Tool use for root-cause questions, such as pulling a publisher's daily breakdown, demand partners or past notes.
- Context from the CRM, so a suggested action can reflect what the AM already tried.
- Thresholds by publisher size or vertical, and awareness of seasonality.
- An owner-triggered resend for a failed Slack send.

## Cost per run

Measured on 20 real runs of the final prompt for 3 AMs and 20 publishers, at $0.10 per million input tokens and $0.50 per million output tokens:

| Run | LLM calls | Input tokens | Output tokens | Cost |
| --- | --- | --- | --- | --- |
| Normal | 3 | 7,031 | 890 to 1,741 | $0.0011 to $0.0016 |
| With one validation retry | 4 | 9,685 | 2,206 | $0.0021 |

The average is $0.0015 per run. That's about 8 cents a year at this scale, and about $8 a year at 100 times the size. LLM cost isn't the constraint here. Hosting and the AMs' trust in the output matter far more. Sonnet 5.5 measured $0.0223 per run in the evals, about $1 a year more for 3 AMs.

Each run logs its tokens and cost, and `GET /runs` shows them per AM.

## How to measure success

I'd take a baseline before rollout and agree on targets with the CS team:

- **Time saved:** minutes per AM per week on summaries, before and after.
- **Reaction time:** days from the start of a problem to the AM contacting the publisher.
- **Flag quality:** how many flags AMs agreed were worth acting on, and which problems they found that the flags missed.
- **Trust:** time to approval (`claimed_at` to `approved_at`, already stored) and how much AMs edit the text once editing exists.
- **Guardrails:** zero wrong numbers reaching an AM, the template fallback rate (`source` in `GET /runs`), and cost per run.

## Evals

`python -m evals.run_evals --paid` runs the real LLM step, including the retry and the template fallback, on the mock data for all 3 AMs: 20 times on Haiku 5.5 and 5 times on Sonnet 5.5. It costs about $0.14, and it's separate from `pytest` because it spends money. Without `--paid` it makes no API calls, and `--regrade FILE` grades a saved run again for free.

Results for the final prompt (saved in `evals/results/run-20261102-184507.jsonl` and `run-20261102-184620.jsonl`):

| Metric | Haiku 5.5 | Sonnet 5.5 |
| --- | --- | --- |
| Summaries graded | 60 | 15 |
| Pass, all checks (95% CI) | 60/60 = 100% (94%-100%) | 15/15 = 100% (80%-100%) |
| Passed on the first attempt | 59/60 | 15/15 |
| Needed a retry | 1 | 0 |
| Template fallbacks | 0 | 0 |
| Numbers checked for their metric | 186 | 57 |
| Summaries with a wrong metric | 0 | 0 |
| Numbers with no metric named | 0 | 0 |
| Summaries with raw field names | 0 | 0 |
| Sentences with a double negative | 2 | 0 |
| Notes stating a cause as fact | 2/100 | 0/25 |
| Tokens per 3-AM run, in / out | 7,164 / 1,524 | 7,031 / 824 |
| Cost per 3-AM run | $0.0015 | $0.0223 |
| Seconds per summary | 3.0 | 2.5 |

**What a pass means.** The summary came from the LLM, not the template, it passed the same `validate_summary` that runs in production, and no number is attached to the wrong metric. The validator can't catch that last one, for example `-20.0%` (fill rate) described as eCPM, so a deterministic check in `evals/run_evals.py` covers it.

**Why a pass can be trusted.** Every run starts with mutation cases: deliberately broken summaries (invented number, wrong sign, missing publisher, wrong metric) that must fail, and correct rewordings that must pass. If one misbehaves, the run stops before any API call.

**What the evals changed.** The first full run passed everything, but reading the output showed problems the pass rate hid, so I changed the prompt and ran it again:

| Metric | Haiku before | Haiku after | Sonnet before | Sonnet after |
| --- | --- | --- | --- | --- |
| Needed a retry | 4 | 1 | 0 | 0 |
| Summaries with raw field names | 0 | 0 | 4 | 0 |
| Sentences with a double negative, like "fell -40.7%" | 10 | 2 | 2 | 0 |
| Notes stating a cause as fact, by regex | 12/100 | 2/100 | 1/25 | 0/25 |
| Notes stating a cause as fact, wider count | 36/100 | 13/100 | 4/25 | 0/25 |
| Output tokens per run | 1,102 | 1,524 | 942 | 824 |
| Cost per run | $0.0013 | $0.0015 | $0.0227 | $0.0223 |

Not everything improved. Haiku now writes about 38% more output, so its cost per run went up slightly. All 4 earlier retries came from the data gap publisher, and those are gone. The remaining one is a new kind: the first attempt left out a note, and the retry fixed it. That happened once in each of the last two Haiku runs and never in the first, so the new prompt may be causing it.

**A metric that fell to 0 without fixing the problem.** My first prompt change took the cause regex from 12/100 to 0/100. A wider count showed no real improvement, with unhedged causes going from 36/100 to 40/100: the model had swapped "driven by" for phrases like "so the drop is on the demand side", which it took from a line in my own prompt. Rewriting that line as an instruction for `suggested_action` brought the wider count down to 13/100. The wider count is a rough one-off script and isn't in the repo, but the regex alone would have overstated the fix.

**Why Haiku.** Both models pass every hard check. Sonnet's wording is cleaner, and the price gap is only about $1 a year for 3 AMs, so this isn't a cost argument. I kept Haiku because the differences are in wording, not correctness, an AM reads every message before approving it, and Sonnet's sample is small. Putting both in front of real AMs is how I'd settle it.

**Limits.** This is 3 inputs from one week of mock data, so the intervals describe repeats on those inputs, not new data. Swapped values inside a list ("fill rate and eCPM are A and B") still pass. The quality of the suggested actions isn't scored.

## Known limitations

- The validator catches invented, rounded, wrong-sign and other-publisher numbers. It doesn't catch a correct number attached to the wrong metric within the same publisher, or qualitative words like "sharply". The AM's approval is the last check.
- Haiku still states causes as fact in about 13 of 100 notes, by a rough count. The validator can't catch this either.
- If the Slack send fails, nothing resends it. If the alerts channel is misconfigured too, the alert itself fails silently.
- The Slack channel name is derived from the AM's name. A real version needs a mapping table.
- SQLite and localhost approval links suit a single-machine demo, not production.

## Questions I'd ask the CS team before building this for real

1. Can I see five real summaries, including ones you were happy with? Who reads them, and what do they do next?
2. Which part takes the longest today: pulling the numbers, deciding what matters, or writing?
3. What size of change makes you act? Is it different for a large publisher than for a small one?
4. Which alerts would be noise to you? What looks like a problem but isn't, such as holidays or known campaigns?
5. When a publisher's numbers drop, what do you actually do first? I want suggested actions to match that, not sound generic.
6. How late does the data arrive, and does it get restated? Is Monday morning late enough for Sunday to be final?
7. Who owns an approved summary? Does it go to a manager or a publisher, and what happens when an AM is away?
8. How often do publishers move between AMs, and where is that mapping kept?
9. Is there anything that must not go to an external LLM or into Slack, such as contract terms or revenue shares?
