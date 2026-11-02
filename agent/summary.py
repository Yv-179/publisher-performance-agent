"""Facts for the LLM, the output schema, the validator and the template fallback. No network calls here."""

import re

from pydantic import BaseModel

INSUFFICIENT_PHRASE = "insufficient data"

METRIC_LABELS = {
    "revenue_per_day": "Revenue",
    "requests_per_day": "Traffic",
    "fill_rate": "Fill rate",
    "ecpm": "eCPM",
}
FLAG_ACTIONS = {
    "revenue_drop": "Check with the publisher and the demand team what changed on the affected days.",
    "revenue_spike": "Confirm with the publisher what drove the change and whether the traffic is valid.",
    "gradual_decline": "Review the demand setup with the publisher before the decline continues.",
    "data_gap": "Ask the data team whether the missing day can be backfilled.",
}

# Dates first, so a date is one token. The lookbehind skips digits inside words, like pub_003.
NUMBER = re.compile(r"(?<![\w.])(?:\d{4}-\d{2}-\d{2}|[-+]?\$?\d+(?:,\d{3})*(?:\.\d+)?%?)")


class PublisherNote(BaseModel):
    publisher_id: str
    summary: str
    suggested_action: str | None


class AmSummary(BaseModel):
    overview: str
    notes: list[PublisherNote]


def pct(change):
    return "n/a" if change is None else f"{change * 100:+.1f}%"


def format_window(window):
    if window.days == 0:
        return None
    return {
        "days_of_data": str(window.days),
        "revenue_per_day": "n/a" if window.revenue_per_day is None else f"${window.revenue_per_day:,.0f}",
        "requests_per_day": "n/a" if window.requests_per_day is None else f"{window.requests_per_day:,.0f}",
        "fill_rate": "n/a" if window.fill_rate is None else f"{window.fill_rate * 100:.1f}%",
        "ecpm": "n/a" if window.ecpm is None else f"${window.ecpm:.2f}",
    }


def format_changes(changes):
    return None if changes is None else {metric: pct(change) for metric, change in changes.items()}


def publisher_facts(report):
    must_mention = [pct(flag.change) for flag in report.flags if flag.change is not None]
    must_mention += report.missing_dates[:1]
    if report.status == "insufficient_data":
        must_mention.append(INSUFFICIENT_PHRASE)
    return {
        "publisher_id": report.publisher_id,
        "publisher_name": report.publisher_name,
        "status": report.status,
        "flags": [
            {"code": flag.code, "metric": flag.metric, "basis": flag.basis, "change": pct(flag.change)}
            for flag in report.flags
        ],
        "this_week": format_window(report.current),
        "last_week": format_window(report.previous),
        "two_weeks_ago": format_window(report.two_weeks_ago),
        "week_over_week": format_changes(report.wow),
        "recent_days_vs_same_days_last_week": format_changes(report.recent),
        "missing_dates": report.missing_dates,
        "must_mention": must_mention,
    }


def needs_note(report):
    return bool(report.flags) or report.status == "insufficient_data"


def am_facts(account_manager, reports, week_end):
    """The only data the LLM sees for one account manager. Every number is already a formatted string."""
    noted = [report for report in reports if needs_note(report)]
    stable = [report for report in reports if not needs_note(report)]
    return {
        "account_manager": account_manager,
        "week_end": week_end.isoformat(),
        "stable_count": str(len(stable)),
        "noted_count": str(len(noted)),
        "stable_publishers": [report.publisher_name for report in stable],
        "publishers": [publisher_facts(report) for report in noted],
    }


def facts_by_account_manager(reports, week_end):
    by_am = {}
    for report in reports:
        by_am.setdefault(report.account_manager, []).append(report)
    return [am_facts(am, by_am[am], week_end) for am in sorted(by_am)]


def normalize(text):
    # Models sometimes write a typographic minus. It's the same number, so it shouldn't fail validation.
    return text.replace("−", "-").replace("–", "-")


def numbers_in(text):
    return NUMBER.findall(normalize(text))


def leaf_strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = value.values()
    elif not isinstance(value, list):
        return []
    return [leaf for item in value for leaf in leaf_strings(item)]


def allowed_numbers(*values):
    return {number for value in values for leaf in leaf_strings(value) for number in numbers_in(leaf)}


def check_numbers(text, allowed, where):
    return [f'{where}: "{number}" is not in the facts' for number in numbers_in(text) if number not in allowed]


def validate_note(note, facts):
    where = facts["publisher_name"]
    allowed = allowed_numbers(facts)
    errors = check_numbers(note.summary, allowed, where)
    errors += check_numbers(note.suggested_action or "", allowed, where)

    summary = normalize(note.summary)
    for required in facts["must_mention"]:
        if required.lower() not in summary.lower():
            errors.append(f'{where}: summary must include "{required}"')
    if facts["flags"] and not note.suggested_action:
        errors.append(f"{where}: a flagged publisher needs a suggested action")
    return errors


def validate_summary(summary, facts):
    """Return a list of problems; empty means the summary is safe to send. Also used by the evals."""
    by_id = {publisher["publisher_id"]: publisher for publisher in facts["publishers"]}
    names = [publisher["publisher_name"] for publisher in facts["publishers"]]
    overview_allowed = allowed_numbers(names, facts["week_end"], facts["stable_count"], facts["noted_count"])
    errors = check_numbers(summary.overview, overview_allowed, "overview")

    seen = [note.publisher_id for note in summary.notes]
    errors += [f"{pid}: not in the facts" for pid in seen if pid not in by_id]
    errors += [f"{pid}: more than one note" for pid in sorted(set(seen)) if seen.count(pid) > 1]
    errors += [f"{pid}: note is missing" for pid in by_id if pid not in seen]

    for note in summary.notes:
        if note.publisher_id in by_id:
            errors += validate_note(note, by_id[note.publisher_id])
    return errors


def template_sentence(flag, publisher):
    if flag["code"] == "data_gap":
        return f"No data for {publisher['missing_dates'][0]}. Comparisons use daily averages over the available days."
    label = METRIC_LABELS[flag["metric"]]
    if flag["code"] == "gradual_decline":
        return f"{label} is {flag['change']} over two weeks."
    if flag["basis"] == "recent_days":
        return f"{label} is {flag['change']} on the most recent days against the same days last week."
    return f"{label} is {flag['change']} week over week."


def template_note(publisher):
    sentences = [template_sentence(flag, publisher) for flag in publisher["flags"]]
    if publisher["status"] == "insufficient_data":
        sentences.append(f"There is {INSUFFICIENT_PHRASE} for a week-over-week comparison.")
    actions = [FLAG_ACTIONS[flag["code"]] for flag in publisher["flags"]]
    return PublisherNote(
        publisher_id=publisher["publisher_id"],
        summary=" ".join(sentences),
        suggested_action=" ".join(dict.fromkeys(actions)) or None,
    )


def template_summary(facts):
    """Deterministic fallback for when the LLM fails. It must always pass validate_summary."""
    return AmSummary(
        overview="Automatic summary of this week's flagged publishers.",
        notes=[template_note(publisher) for publisher in facts["publishers"]],
    )


def render_message(summary, facts, source="llm"):
    names = {publisher["publisher_id"]: publisher["publisher_name"] for publisher in facts["publishers"]}
    lines = [f"*Weekly publisher summary, week ending {facts['week_end']}*", summary.overview]
    for note in summary.notes:
        lines += ["", f"*{names[note.publisher_id]}*", note.summary]
        if note.suggested_action:
            lines.append(f"Suggested: {note.suggested_action}")
    if facts["stable_publishers"]:
        lines += ["", f"Stable ({facts['stable_count']}): {', '.join(facts['stable_publishers'])}"]
    if source == "template":
        lines += ["", "_The AI summary was unavailable, so this message comes from a fixed template._"]
    return "\n".join(lines)
