"""Evals for the LLM step. Separate from pytest because they make paid API calls.

Run from the repo root:
    python -m evals.run_evals                  # Free: mutation cases and the cost estimate.
    python -m evals.run_evals --paid           # Calls the API and prints the results table.
    python -m evals.run_evals --regrade FILE   # Free: re-grades a saved run after a check changes.

Calls generate_summary directly, not /run, because a claim in agent/store.py would use up the demo week.
"""

import argparse
import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path

import anthropic

from agent.analytics import analyze
from agent.llm import Usage, attempt_errors, generate_summary
from agent.summary import (
    NUMBER,
    AmSummary,
    facts_by_account_manager,
    normalize,
    template_summary,
    validate_summary,
)
from mock_api.main import load_rows

WEEK_END = date(2026, 11, 1)
RESULTS_DIR = Path(__file__).resolve().parent / "results"

# Haiku is the candidate, so it gets the samples. Sonnet is a reference at 20x the price.
REPS_BY_MODEL = {"claude-haiku-5-5": 20, "claude-sonnet-5-5": 5}
# Per 3-AM run. Haiku is measured. Sonnet is the same tokens at Sonnet's prices, so it is only a guess.
ESTIMATED_RUN_COST_USD = {"claude-haiku-5-5": 0.0011, "claude-sonnet-5-5": 0.023}
DEFAULT_BUDGET_USD = 0.50
MAX_WORKERS = 4
REQUEST_TIMEOUT_S = 120

CHANGE_WINDOWS = ("week_over_week", "recent_days_vs_same_days_last_week")
VALUE_WINDOWS = ("this_week", "last_week", "two_weeks_ago")
# Includes the field names, because models sometimes copy them from the facts into the text.
METRIC_WORDS = {
    "revenue_per_day": "revenue(?:_per_day)?",
    "requests_per_day": "traffic|requests?(?:_per_day)?",
    "fill_rate": "fill(?:[-_ ]rates?)?",
    "ecpm": "e?cpms?",
}
RAW_FIELD = re.compile(r"\b[a-z]+_[a-z0-9_]+\b")
METRIC_WORD = re.compile("|".join(rf"(?P<{name}>\b(?:{words})\b)" for name, words in METRIC_WORDS.items()), re.I)
SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
DOUBLE_NEGATIVE = re.compile(r"\b(down|fell|fallen|dropped|declined|decreased)\b[^.,;]{0,12}-\d", re.I)
CAUSE_WORD = re.compile(r"\b(driven by|caused by|due to|because of|as a result of)\b", re.I)
HEDGE_WORD = re.compile(r"\b(looks?|appears?|may|might|seems?|could|likely|possibly|check)\b", re.I)
# "fill rate and eCPM are ..." names both metrics for the numbers that follow.
METRIC_LIST_GAP = re.compile(r"\s*(?:,\s*and|,|and|&|/)\s*")
# "-20.0% drop in fill rate" or "$958 a day in revenue": the metric comes right after its number.
NUMBER_THEN_METRIC_GAP = re.compile(
    r"\s*(?:(?:a day|per day|daily|weekly|drop|decline|fall|rise|increase|decrease|change|jump|dip)\s+)*"
    r"(?:(?:in|of)\s+)?(?:(?:daily|weekly)\s+)?"
)


def load_facts():
    return facts_by_account_manager(analyze(load_rows(), WEEK_END), WEEK_END)


def metric_owners(publisher):
    """Map each metric value in one publisher's facts to the metrics it belongs to."""
    owners = defaultdict(set)
    for window in VALUE_WINDOWS + CHANGE_WINDOWS:
        for metric, value in (publisher[window] or {}).items():
            if metric in METRIC_WORDS:
                owners[value].add(metric)
    for flag in publisher["flags"]:
        if flag["metric"]:
            owners[flag["change"]].add(flag["metric"])
    return owners


def attributions(text):
    """Yield each number with the metrics the text names for it. An empty set means it names none."""
    for sentence in SENTENCE_BREAK.split(normalize(text)):
        tokens = sorted([*METRIC_WORD.finditer(sentence), *NUMBER.finditer(sentence)], key=lambda token: token.start())
        named = set()
        previous = None
        for token, following in zip(tokens, [*tokens[1:], None]):
            if token.lastgroup:
                listed = previous and previous.lastgroup and METRIC_LIST_GAP.fullmatch(
                    sentence, previous.end(), token.start()
                )
                named = named | {token.lastgroup} if listed else {token.lastgroup}
            elif (
                following
                and following.lastgroup
                and NUMBER_THEN_METRIC_GAP.fullmatch(sentence, token.end(), following.start())
            ):
                yield token.group(), {following.lastgroup}
            else:
                yield token.group(), set(named)
            previous = token


def metric_problems(summary, facts):
    """Catch what validate_summary can't: a correct number attached to the wrong metric of the same publisher.

    Returns (wrong, unnamed, checked). Wrong fails the case. Unnamed is reported only, because a number with no
    metric is unclear but not false. Checked shows how much a zero in wrong is worth. Limit: swapped values
    inside a list ("fill rate and eCPM are A and B") still pass.
    """
    by_id = {publisher["publisher_id"]: publisher for publisher in facts["publishers"]}
    wrong, unnamed = [], []
    checked = 0
    for note in summary.notes:
        publisher = by_id.get(note.publisher_id)
        if publisher is None:  # validate_summary reports this one.
            continue
        owners = metric_owners(publisher)
        for text in (note.summary, note.suggested_action or ""):
            for number, named in attributions(text):
                # Dates, day counts and invented numbers have no owner; the last are validate_summary's job.
                if number not in owners:
                    continue
                if not named:
                    unnamed.append(f'{publisher["publisher_name"]}: "{number}" has no metric named')
                    continue
                checked += 1
                if not named & owners[number]:
                    wrong.append(
                        f'{publisher["publisher_name"]}: "{number}" is {sorted(owners[number])}, '
                        f"but the text says {sorted(named)}"
                    )
    return wrong, unnamed, checked


def raw_field_names(summary):
    """Field names and ids from the facts, like requests_per_day. Reported only: not false, but odd for an AM."""
    texts = [summary.overview] + [text for note in summary.notes for text in (note.summary, note.suggested_action or "")]
    return sorted({name for text in texts for name in RAW_FIELD.findall(text)})


def wording_problems(summary):
    """Rough regexes over the notes, reported only: "fell -40.7%" reads badly, but the number in it is right.

    Returns (double_negatives, stated_causes): the matching sentences, and one entry per note that states a cause
    as fact. The overview stays out, because it has to say why a publisher comes first.
    """
    double_negatives, stated_causes = [], []
    for note in summary.notes:
        sentences = [
            sentence
            for text in (note.summary, note.suggested_action or "")
            for sentence in SENTENCE_BREAK.split(normalize(text))
        ]
        double_negatives += [sentence for sentence in sentences if DOUBLE_NEGATIVE.search(sentence)]
        causes = [sentence for sentence in sentences if CAUSE_WORD.search(sentence) and not HEDGE_WORD.search(sentence)]
        if causes:
            stated_causes.append(" ".join(causes))
    return double_negatives, stated_causes


def grade(summary, facts):
    wrong, unnamed, checked = metric_problems(summary, facts)
    double_negatives, stated_causes = wording_problems(summary)
    return {
        "validator_errors": validate_summary(summary, facts),
        "wrong_metric": wrong,
        "unnamed_metric": unnamed,
        "numbers_checked": checked,
        "raw_fields": raw_field_names(summary),
        "double_negatives": double_negatives,
        "stated_causes": stated_causes,
    }


def mutation_cases(all_facts):
    """Return (name, summary, facts, expected), where expected is None, "validator" or "metric"."""
    facts = next(item for item in all_facts if item["account_manager"] == "Dana Kessler")

    def broken_note(text):
        summary = template_summary(facts)
        summary.notes[0].summary = text
        return summary

    missing_publisher = template_summary(facts)
    missing_publisher.notes.pop(0)
    empty = template_summary(facts)
    empty.notes.clear()
    other_publisher = facts["publishers"][1]["this_week"]["revenue_per_day"]

    cases = [(f"template for {item['account_manager']}", template_summary(item), item, None) for item in all_facts]
    written = {
        "correct, metric first": (
            "Revenue is -40.7% on the most recent days, with fill rate at -20.0% and eCPM at -24.2%, "
            "while traffic is only -2.1%."
        ),
        "correct, number first": "Revenue is -40.7%, with a -20.0% drop in fill rate and a -24.2% drop in eCPM.",
        "correct, metric list": "Revenue is -40.7%, while fill rate and eCPM are -20.0% and -24.2%.",
        "correct, from and to": "Revenue is -40.7%. Fill rate fell from 76.2% to 67.6%.",
        "correct, raw field name": "Revenue is -40.7%, while requests_per_day is only -2.1%.",
    }
    cases += [(name, broken_note(text), facts, None) for name, text in written.items()]
    cases += [
        ("no notes", empty, facts, "validator"),
        ("missing publisher", missing_publisher, facts, "validator"),
        ("invented number", broken_note("Revenue is -40.7% and -12.3% overall."), facts, "validator"),
        ("wrong sign", broken_note("Revenue is +40.7%."), facts, "validator"),
        ("other publisher's number", broken_note(f"Revenue is -40.7%, at {other_publisher} a day."), facts, "validator"),
        ("wrong metric", broken_note("Revenue is -40.7%, and eCPM is -20.0%."), facts, "metric"),
        ("wrong metric, number first", broken_note("Revenue is -40.7%, with a -20.0% drop in eCPM."), facts, "metric"),
        ("two metrics swapped", broken_note("Revenue is -40.7%, fill rate is -24.2% and eCPM is -20.0%."), facts, "metric"),
    ]
    return cases


def run_mutations(all_facts):
    """Prove the checks can fail before paying for a pass from them. Returns True if every case behaved."""
    print("Mutation cases (no API calls):")
    all_ok = True
    for name, summary, facts, expected in mutation_cases(all_facts):
        graded = grade(summary, facts)
        validator, wrong = bool(graded["validator_errors"]), bool(graded["wrong_metric"])
        if expected == "validator":
            ok, outcome = validator, "caught by the validator"
        elif expected == "metric":
            # Only counts if the validator misses it: this is the gap the metric check exists to close.
            ok, outcome = wrong and not validator, "caught by the metric check, the validator misses it"
        else:
            ok, outcome = not validator and not wrong, "passes both checks"
        all_ok = all_ok and ok
        print(f"  {'ok  ' if ok else 'FAIL'} {name:<30} {outcome if ok else f'expected: {outcome}; got {graded}'}")
    print()
    return all_ok


class RecordingClient:
    """Wraps the real client so the eval sees every attempt, while generate_summary runs exactly as in production."""

    def __init__(self, client):
        self.client = client
        self.messages = self
        self.calls = 0
        self.responses = []
        self.api_errors = []

    def parse(self, **kwargs):
        self.calls += 1
        try:
            response = self.client.messages.parse(**kwargs)
        except anthropic.APIError as error:
            self.api_errors.append(type(error).__name__)
            raise
        self.responses.append(response)
        return response


def run_case(client, facts, model, rep):
    recorder = RecordingClient(client)
    started = time.monotonic()
    result = generate_summary(facts, recorder, model)
    seconds = time.monotonic() - started

    served_elsewhere = sorted({response.model for response in recorder.responses if not response.model.startswith(model)})
    return {
        "model": model,
        "rep": rep,
        "account_manager": result.account_manager,
        "source": result.source,
        "calls": recorder.calls,
        # A failure of the API, not of the model, so these rows stay out of the pass rate.
        "harness_errors": recorder.api_errors + [f"served by {name}" for name in served_elsewhere],
        "attempts": [
            {
                "stop_reason": response.stop_reason,
                "errors": attempt_errors(response, facts),
                "summary": response.parsed_output.model_dump() if response.parsed_output else None,
            }
            for response in recorder.responses
        ],
        "summary": result.summary.model_dump(),
        "input_tokens": result.usage.input_tokens,
        "output_tokens": result.usage.output_tokens,
        "cost_usd": result.usage.cost_usd(model),
        "seconds": round(seconds, 2),
        **grade(result.summary, facts),
    }


def passed(row):
    # A template always passes the validator, so only an LLM summary can count as a pass.
    return row["source"] == "llm" and not row["validator_errors"] and not row["wrong_metric"]


def wilson_interval(passes, total, z=1.96):
    """95% interval for a pass rate. Unlike the plain formula, it stays honest at 0% and 100% on small samples."""
    if not total:
        return 0.0, 0.0
    rate = passes / total
    denominator = 1 + z**2 / total
    center = (rate + z**2 / (2 * total)) / denominator
    margin = z * math.sqrt(rate * (1 - rate) / total + z**2 / (4 * total**2)) / denominator
    return center - margin, center + margin


REPORT_LABELS = (
    "Summaries graded",
    "Pass, all checks (95% CI)",
    "Passed on the first attempt",
    "Needed a retry",
    "Template fallbacks",
    "Numbers checked for their metric",
    "Summaries with a wrong metric",
    "Numbers with no metric named",
    "Summaries with raw field names",
    "Sentences with a double negative",
    "Notes stating a cause as fact",
    "Tokens per 3-AM run, in / out",
    "Cost per 3-AM run",
    "Total cost",
    "Seconds per summary",
    "API errors (not graded)",
)


def report_column(rows, am_count):
    graded = [row for row in rows if not row["harness_errors"]]
    passes = sum(passed(row) for row in graded)
    low, high = wilson_interval(passes, len(graded))
    usage = Usage()
    for row in rows:
        usage.add(row["input_tokens"], row["output_tokens"])
    runs = len(rows) / am_count
    total_cost = sum(row["cost_usd"] for row in rows)
    share = passes / len(graded) if graded else 0
    notes = sum(len(row["summary"]["notes"]) for row in graded)
    return (
        str(len(graded)),
        f"{passes}/{len(graded)} = {share:.0%} ({low:.0%}-{high:.0%})",
        f"{sum(passed(row) and row['calls'] == 1 for row in graded)}/{len(graded)}",
        str(sum(row["calls"] > 1 for row in graded)),
        str(sum(row["source"] == "template" for row in graded)),
        str(sum(row["numbers_checked"] for row in graded)),
        str(sum(bool(row["wrong_metric"]) for row in graded)),
        str(sum(len(row["unnamed_metric"]) for row in graded)),
        str(sum(bool(row["raw_fields"]) for row in graded)),
        str(sum(len(row["double_negatives"]) for row in graded)),
        f"{sum(len(row['stated_causes']) for row in graded)}/{notes}",
        f"{usage.input_tokens / runs:,.0f} / {usage.output_tokens / runs:,.0f}",
        f"${total_cost / runs:.4f}",
        f"${total_cost:.4f}",
        f"{sum(row['seconds'] for row in rows) / len(rows):.1f}",
        str(len(rows) - len(graded)),
    )


def print_report(rows, am_count):
    by_model = defaultdict(list)
    for row in rows:
        by_model[row["model"]].append(row)

    print("| Metric | " + " | ".join(by_model) + " |")
    print("|---" * (len(by_model) + 1) + "|")
    columns = [report_column(model_rows, am_count) for model_rows in by_model.values()]
    for label, *values in zip(REPORT_LABELS, *columns):
        print(f"| {label} | " + " | ".join(values) + " |")

    print("\nProblems, by case:")
    found = False
    for row in rows:
        where = f"{row['model']} rep {row['rep']} {row['account_manager']}"
        details = row["harness_errors"] + row["validator_errors"] + row["wrong_metric"]
        if row["calls"] > 1 and row["attempts"]:
            details = [f"first attempt: {error}" for error in row["attempts"][0]["errors"]] + details
        if row["source"] == "template":
            details = ["fell back to the template"] + details
        for detail in details:
            found = True
            print(f"  {where}: {detail}")
    if not found:
        print("  none")


def regrade(path, all_facts):
    """Grade a saved run again for free, so a change to a check doesn't mean paying for new summaries."""
    by_am = {facts["account_manager"]: facts for facts in all_facts}
    rows = []
    for line in Path(path).read_text().splitlines():
        row = json.loads(line)
        row.update(grade(AmSummary.model_validate(row["summary"]), by_am[row["account_manager"]]))
        rows.append(row)
    return rows


def load_api_key(path):
    """Parse .env by hand, because a line with a space after "=" doesn't survive `source .env`."""
    env_file = Path(path)
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "ANTHROPIC_API_KEY" and value.strip():
                return value.strip()
    return os.getenv("ANTHROPIC_API_KEY")


def plan(args):
    """Return {model: reps} for this run."""
    models = args.models or list(REPS_BY_MODEL)
    return {model: args.reps or REPS_BY_MODEL[model] for model in models}


def print_estimate(reps_by_model, budget):
    total = 0
    print("Paid run estimate:")
    for model, reps in reps_by_model.items():
        cost = reps * ESTIMATED_RUN_COST_USD[model]
        total += cost
        print(f"  {model}: {reps} reps x 3 AMs, about ${cost:.3f}")
    # Worst case: every summary needs its one retry, which doubles the calls.
    print(f"  Total about ${total:.3f}, at most about ${total * 2:.3f} if every summary retries. Stops at ${budget:.2f}.")


def run_paid(client, all_facts, reps_by_model, budget):
    RESULTS_DIR.mkdir(exist_ok=True)
    path = RESULTS_DIR / f"run-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    rows = []
    spent = 0.0
    with path.open("w") as output, ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(run_case, client, facts, model, rep)
            for model, reps in reps_by_model.items()
            for rep in range(reps)
            for facts in all_facts
        ]
        for future in as_completed(futures):
            row = future.result()
            # Written as each case finishes, so a crash doesn't lose calls that were already paid for.
            output.write(json.dumps(row) + "\n")
            output.flush()
            rows.append(row)
            spent += row["cost_usd"]
            if spent >= budget:
                print(f"Stopped at the ${budget:.2f} budget after {len(rows)} summaries.")
                executor.shutdown(wait=False, cancel_futures=True)
                break
    print(f"Saved to {path}\n")
    return rows


def main():
    parser = argparse.ArgumentParser(description="Evals for the LLM step.")
    parser.add_argument("--paid", action="store_true", help="call the API; without this flag nothing is spent")
    parser.add_argument("--regrade", metavar="FILE", help="re-grade a saved run instead of calling the API")
    parser.add_argument("--reps", type=int, help="repeats per model, instead of the defaults")
    parser.add_argument("--models", nargs="+", choices=list(REPS_BY_MODEL), help="only these models")
    parser.add_argument("--budget-usd", type=float, default=DEFAULT_BUDGET_USD, help="stop once this much is spent")
    parser.add_argument("--env-file", default=".env", help="where to read ANTHROPIC_API_KEY from")
    args = parser.parse_args()

    all_facts = load_facts()
    if not run_mutations(all_facts):
        sys.exit("A mutation case misbehaved, so the checks can't be trusted. No API calls were made.")

    if args.regrade:
        print_report(regrade(args.regrade, all_facts), len(all_facts))
        return

    reps_by_model = plan(args)
    print_estimate(reps_by_model, args.budget_usd)
    if not args.paid:
        print("Nothing was spent. Add --paid to call the API.")
        return

    api_key = load_api_key(args.env_file)
    if not api_key:
        sys.exit(f"ANTHROPIC_API_KEY not found in {args.env_file} or the environment.")
    client = anthropic.Anthropic(api_key=api_key, timeout=REQUEST_TIMEOUT_S)
    print()
    print_report(run_paid(client, all_facts, reps_by_model, args.budget_usd), len(all_facts))


if __name__ == "__main__":
    main()
