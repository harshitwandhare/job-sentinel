"""Tests for the answer-gap log.

The rule that matters most here is negative: nothing a form sends can cause an
answer to be stored. The capture path records questions. Answering one is an
explicit, separate step. Several tests below exist only to hold that line.
"""

from __future__ import annotations

import json

import pytest

from job_sentinel.profile.answers import FieldKind
from job_sentinel.profile.gaps import Gap, GapLog, load_gaps, record_gaps, save_gaps


@pytest.fixture
def gaps_file(tmp_path):
    return tmp_path / "answer-gaps.json"


def observed(label: str, **kw):
    return {"label": label, **kw}


# ── recording ───────────────────────────────────────────────────────────────


def test_records_a_new_question(gaps_file):
    log, added, bumped = record_gaps([observed("Why do you want to work here?")], path=gaps_file)
    assert (added, bumped) == (1, 0)
    assert log.gaps[0].label == "Why do you want to work here?"
    assert log.gaps[0].seen == 1


def test_the_same_question_twice_is_one_gap_counted_twice(gaps_file):
    log, _, _ = record_gaps([observed("Preferred start date")], path=gaps_file)
    save_gaps(log, gaps_file)
    log, added, bumped = record_gaps([observed("Preferred start date")], path=gaps_file)

    assert (added, bumped) == (0, 1)
    assert len(log.gaps) == 1
    assert log.gaps[0].seen == 2


def test_wording_differences_that_do_not_change_the_question_collapse(gaps_file):
    # Forms decorate the same question differently every time. If punctuation
    # produced separate gaps the log would be a list of near-duplicates and
    # the counts, which are the whole point, would be meaningless.
    log, _, _ = record_gaps(
        [
            observed("Preferred start date"),
            observed("Preferred start date *"),
            observed("  preferred start DATE:  "),
        ],
        path=gaps_file,
    )
    assert len(log.gaps) == 1
    assert log.gaps[0].seen == 3


def test_the_newest_wording_is_the_one_kept(gaps_file):
    # It is the wording the applicant will see next.
    log, _, _ = record_gaps([observed("Start date")], path=gaps_file)
    save_gaps(log, gaps_file)
    log, _, _ = record_gaps([observed("START DATE")], path=gaps_file)
    assert log.gaps[0].label == "START DATE"


def test_an_entry_with_no_label_is_dropped(gaps_file):
    # Stored under an empty key it would collide with every other such entry.
    log, added, _ = record_gaps([observed(""), observed("   "), {"kind": "text"}], path=gaps_file)
    assert added == 0
    assert log.gaps == []


def test_an_unknown_control_kind_falls_back_to_text(gaps_file):
    log, _, _ = record_gaps([observed("Something", kind="hologram")], path=gaps_file)
    assert log.gaps[0].kind is FieldKind.TEXT


def test_options_are_kept_but_a_country_picker_is_truncated(gaps_file):
    log, _, _ = record_gaps(
        [observed("Country", kind="select", options=[f"c{i}" for i in range(200)])],
        path=gaps_file,
    )
    assert len(log.gaps[0].options) == 25


def test_sources_accumulate_without_unbounded_growth(gaps_file):
    log = None
    for i in range(12):
        log, _, _ = record_gaps(
            [observed("Gender", url=f"https://example.com/{i}")], path=gaps_file, log=log
        )
    assert len(log.gaps[0].sources) == 5
    # Newest first, so the most recent posting is the one offering context.
    assert log.gaps[0].sources[0] == "https://example.com/11"


def test_the_same_url_is_not_recorded_twice(gaps_file):
    log = None
    for _ in range(3):
        log, _, _ = record_gaps(
            [observed("Gender", url="https://example.com/x")], path=gaps_file, log=log
        )
    assert log.gaps[0].sources == ["https://example.com/x"]
    assert log.gaps[0].seen == 3


# ── the line the design rests on ────────────────────────────────────────────


def test_a_value_sent_by_a_form_is_never_stored(gaps_file):
    # A page can reach the capture endpoint. If it could smuggle an answer in,
    # an employer's form could write the applicant's answer bank.
    log, _, _ = record_gaps(
        [{"label": "Salary expectation", "value": "$1", "answer": "$1"}], path=gaps_file
    )
    stored = log.gaps[0].model_dump()
    assert "value" not in stored
    assert "answer" not in stored
    assert "$1" not in json.dumps(stored)


def test_a_free_text_question_is_flagged_rather_than_guessed(gaps_file):
    # "Why this company" cannot be derived from a profile, so the log marks it
    # as needing writing instead of suggesting anything.
    log, _, _ = record_gaps(
        [observed("Why do you want to join us?", kind="textarea")], path=gaps_file
    )
    assert log.gaps[0].is_free_text is True


def test_a_textarea_with_options_is_not_free_text(gaps_file):
    log, _, _ = record_gaps(
        [observed("Pick one", kind="textarea", options=["a", "b"])], path=gaps_file
    )
    assert log.gaps[0].is_free_text is False


# ── ordering and removal ────────────────────────────────────────────────────


def test_ranked_puts_the_most_asked_question_first(gaps_file):
    log = GapLog(
        gaps=[
            Gap(label="rare", key="rare", seen=1),
            Gap(label="constant", key="constant", seen=40),
            Gap(label="sometimes", key="sometimes", seen=7),
        ]
    )
    assert [g.label for g in log.ranked()] == ["constant", "sometimes", "rare"]


def test_ranked_breaks_ties_alphabetically_so_output_can_be_diffed(gaps_file):
    log = GapLog(
        gaps=[
            Gap(label="b", key="b", seen=2),
            Gap(label="a", key="a", seen=2),
        ]
    )
    assert [g.label for g in log.ranked()] == ["a", "b"]


def test_drop_removes_a_gap_by_any_equivalent_wording():
    log = GapLog(gaps=[Gap(label="Start date", key="start date", seen=3)])
    assert log.drop("  START DATE: ") is True
    assert log.gaps == []


def test_drop_reports_when_nothing_matched():
    assert GapLog().drop("anything") is False


# ── persistence ─────────────────────────────────────────────────────────────


def test_a_saved_log_round_trips(gaps_file):
    log, _, _ = record_gaps(
        [observed("Veteran status", kind="select", options=["Yes", "No"])], path=gaps_file
    )
    save_gaps(log, gaps_file)

    back = load_gaps(gaps_file)
    assert back.gaps[0].label == "Veteran status"
    assert back.gaps[0].options == ["Yes", "No"]
    assert back.updated


def test_a_missing_file_is_an_empty_log_not_an_error(tmp_path):
    assert load_gaps(tmp_path / "nope.json").gaps == []


def test_a_corrupt_log_does_not_fail_a_filling_run(gaps_file):
    # The questions will be recorded again on the next form. Failing the run
    # over a damaged convenience file would be the worse trade.
    gaps_file.write_text("{ this is not json", encoding="utf-8")
    assert load_gaps(gaps_file).gaps == []


def test_saving_creates_the_directory(tmp_path):
    target = tmp_path / "fresh" / "answer-gaps.json"
    save_gaps(GapLog(), target)
    assert target.is_file()
