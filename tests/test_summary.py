from datetime import date

import pytest

from agent.analytics import analyze
from agent.summary import (
    AmSummary,
    PublisherNote,
    facts_by_account_manager,
    numbers_in,
    render_message,
    template_summary,
    validate_summary,
)
from mock_api.main import load_rows

WEEK_END = date(2026, 11, 1)
DROP = "pub_003"
MISSING_DAY = "pub_006"
NEW = "pub_012"
SPIKE = "pub_009"
FILL_DECLINE = "pub_016"


@pytest.fixture(scope="module")
def all_facts():
    return facts_by_account_manager(analyze(load_rows(), WEEK_END), WEEK_END)


@pytest.fixture(scope="module")
def dana(all_facts):
    return next(facts for facts in all_facts if facts["account_manager"] == "Dana Kessler")


@pytest.fixture(scope="module")
def omer(all_facts):
    return next(facts for facts in all_facts if facts["account_manager"] == "Omer Tal")


def publisher(facts, publisher_id):
    return next(p for p in facts["publishers"] if p["publisher_id"] == publisher_id)


def valid_summary(facts):
    return template_summary(facts).model_copy(deep=True)


def set_note(am_summary, publisher_id, **fields):
    note = next(n for n in am_summary.notes if n.publisher_id == publisher_id)
    for name, value in fields.items():
        setattr(note, name, value)
    return am_summary


def test_facts_cover_only_publishers_that_need_a_note(all_facts):
    noted = {p["publisher_id"] for facts in all_facts for p in facts["publishers"]}
    assert noted == {DROP, MISSING_DAY, SPIKE, NEW, FILL_DECLINE}


def test_stable_publishers_are_listed_by_name_only(dana):
    assert dana["stable_count"] == "5"
    assert "Bluepine Gazette" in dana["stable_publishers"]


def test_numbers_are_formatted_strings(dana):
    drop = publisher(dana, DROP)
    assert drop["must_mention"] == ["-40.7%"]
    assert drop["week_over_week"]["revenue_per_day"] == "-21.3%"
    assert drop["this_week"]["ecpm"].startswith("$")


def test_new_publisher_has_no_comparison_and_must_say_insufficient_data(omer):
    new = publisher(omer, NEW)
    assert new["week_over_week"] is None
    assert new["last_week"] is None
    assert new["must_mention"] == ["insufficient data"]


def test_number_extraction():
    text = "Revenue is -40.7% ($2,873 a day, fill 68.2%) on 2026-10-27, up +110.0% at pub_003."
    assert numbers_in(text) == ["-40.7%", "$2,873", "68.2%", "2026-10-27", "+110.0%"]


def test_typographic_minus_counts_as_a_minus():
    assert numbers_in("Revenue is −40.7%.") == ["-40.7%"]


def test_template_always_passes_the_validator(all_facts):
    for facts in all_facts:
        assert validate_summary(template_summary(facts), facts) == []


def test_invented_number_fails(dana):
    summary = set_note(valid_summary(dana), DROP, summary="Revenue is -40.7% and -12.3% overall.")
    assert any('"-12.3%"' in error for error in validate_summary(summary, dana))


def test_rounded_number_fails(dana):
    summary = set_note(valid_summary(dana), DROP, summary="Revenue is -40.7%, so about -41%.")
    assert any('"-41%"' in error for error in validate_summary(summary, dana))


def test_wrong_sign_fails(dana):
    summary = set_note(valid_summary(dana), DROP, summary="Revenue is +40.7%.")
    assert validate_summary(summary, dana) != []


def test_number_from_another_publisher_fails(dana):
    other = publisher(dana, MISSING_DAY)["this_week"]["revenue_per_day"]
    summary = set_note(valid_summary(dana), DROP, summary=f"Revenue is -40.7%, at {other} a day.")
    assert any(other in error for error in validate_summary(summary, dana))


def test_invented_date_fails(dana):
    summary = set_note(valid_summary(dana), MISSING_DAY, summary="No data for 2026-10-27 or 2026-10-28.")
    assert any("2026-10-28" in error for error in validate_summary(summary, dana))


def test_number_in_the_action_is_checked_too(dana):
    summary = set_note(valid_summary(dana), DROP, suggested_action="Recover the lost $9,999.")
    assert any("$9,999" in error for error in validate_summary(summary, dana))


def test_metric_in_the_overview_fails(dana):
    summary = valid_summary(dana)
    summary.overview = "Cobalt Gaming Hub is -40.7%."
    assert any(error.startswith("overview") for error in validate_summary(summary, dana))


def test_counts_in_the_overview_pass(dana):
    summary = valid_summary(dana)
    summary.overview = f"Look at Cobalt Gaming Hub first; {dana['noted_count']} publishers need attention."
    assert validate_summary(summary, dana) == []


def test_missing_flagged_publisher_fails(dana):
    summary = valid_summary(dana)
    summary.notes = [note for note in summary.notes if note.publisher_id != DROP]
    assert f"{DROP}: note is missing" in validate_summary(summary, dana)


def test_unknown_publisher_fails(dana):
    summary = valid_summary(dana)
    summary.notes.append(PublisherNote(publisher_id="pub_999", summary="Fine.", suggested_action=None))
    assert "pub_999: not in the facts" in validate_summary(summary, dana)


def test_duplicate_note_fails(dana):
    summary = valid_summary(dana)
    summary.notes.append(summary.notes[0])
    assert any("more than one note" in error for error in validate_summary(summary, dana))


def test_flagged_publisher_needs_an_action(dana):
    summary = set_note(valid_summary(dana), DROP, suggested_action=None)
    assert any("suggested action" in error for error in validate_summary(summary, dana))


def test_headline_number_must_appear(dana):
    summary = set_note(valid_summary(dana), DROP, summary="Revenue fell sharply.")
    assert any('"-40.7%"' in error for error in validate_summary(summary, dana))


def test_new_publisher_must_say_insufficient_data(omer):
    summary = set_note(valid_summary(omer), NEW, summary="Looks fine so far.")
    assert any("insufficient data" in error for error in validate_summary(summary, omer))


def test_new_publisher_does_not_need_an_action(omer):
    summary = set_note(valid_summary(omer), NEW, suggested_action=None)
    assert validate_summary(summary, omer) == []


def test_render_lists_notes_and_stable_publishers(dana):
    message = render_message(template_summary(dana), dana, source="llm")
    assert "*Cobalt Gaming Hub*" in message
    assert "Stable (5):" in message
    assert "fixed template" not in message


def test_render_discloses_the_template(dana):
    assert "fixed template" in render_message(template_summary(dana), dana, source="template")


def test_schema_round_trips():
    summary = AmSummary(overview="x", notes=[PublisherNote(publisher_id="p", summary="s", suggested_action=None)])
    assert AmSummary.model_validate_json(summary.model_dump_json()) == summary
