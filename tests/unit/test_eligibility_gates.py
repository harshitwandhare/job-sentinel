"""Gates that decide whether a posting is worth an application.

Each test here stands for a posting that was screened wrongly before the fix,
so the wording is kept close to what the real boards publish.
"""

from __future__ import annotations

import json

import pytest

from job_sentinel.core.eligibility import (
    Status,
    _resolve,
    _unpack,
    graduation_excluded,
    graduation_window,
    screen_text,
    split_sentences,
)

PREAMBLE = (
    "We are hiring an engineering intern for summer 2027. You will work on the "
    "platform team, write production code, review other people's changes and "
    "ship to customers during the internship. The team is small and you will "
    "own a project end to end with a mentor alongside you. "
)


class TestSponsorshipCarveOut:
    """A denial that names its own exception is not a blocker."""

    def test_denial_with_f1_exception_is_a_caution_not_a_block(self) -> None:
        text = PREAMBLE + (
            "Candidates selected for an internship must have valid U.S. work "
            "authorization for the full duration of the internship. Acme does not "
            "provide immigration sponsorship for internship positions; however, "
            "candidates who are independently eligible for employment "
            "authorization, including eligible F-1 students, may apply."
        )
        verdict = screen_text(text)
        assert verdict.status is Status.ELIGIBLE
        assert not verdict.blockers
        assert any("exception" in explain for explain, _ in verdict.cautions)

    def test_exception_in_the_following_sentence_still_counts(self) -> None:
        text = PREAMBLE + (
            "We will not sponsor a visa for this role. However, F-1 students on "
            "CPT or OPT are welcome to apply."
        )
        assert screen_text(text).status is Status.ELIGIBLE

    def test_plain_denial_still_blocks(self) -> None:
        text = PREAMBLE + (
            "Acme does not provide visa sponsorship for this position and is "
            "unable to sponsor candidates now or in the future."
        )
        verdict = screen_text(text)
        assert verdict.status is Status.BLOCKED
        assert verdict.blockers


class TestGraduationWindow:
    """A window written as a range must be read as a range."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Graduating in Fall/Winter 2027 or Spring/Summer 2028.", {2027, 2028}),
            ("Expected graduation between December 2027 and June 2028.", {2027, 2028}),
            ("Anticipated graduation date: May 2027.", {2027}),
            ("You will be writing Python in 2027 and 2028.", set()),
        ],
    )
    def test_every_year_in_the_clause_is_collected(self, text: str, expected: set[int]) -> None:
        years, _ = graduation_window(text)
        assert years == expected

    def test_a_range_ending_in_the_candidates_year_does_not_exclude(self) -> None:
        text = "Graduating in Fall/Winter 2027 or Spring/Summer 2028."
        assert graduation_excluded(text, 2028) is False

    def test_open_ended_window_does_not_exclude_a_later_year(self) -> None:
        text = "Currently enrolled with an expected graduation date of December 2027 or later."
        years, open_ended = graduation_window(text)
        assert years == {2027}
        assert open_ended is True
        assert graduation_excluded(text, 2028) is False

    def test_a_window_that_closes_first_does_exclude(self) -> None:
        text = "Expected graduation date in Winter 2026/Spring 2027."
        assert graduation_excluded(text, 2028) is True

    def test_silence_is_not_exclusion(self) -> None:
        assert graduation_excluded("No graduation requirement is stated here.", 2028) is False

    def test_returning_to_study_is_not_exclusion(self) -> None:
        text = "Graduating in 2027. You must be returning to school after the internship."
        assert graduation_excluded(text, 2028) is False


class TestAshbyPostingSelection:
    """Ashby has no per-posting endpoint, so the right row must be picked."""

    BOARD = json.dumps(
        {
            "jobs": [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "title": "Head of Sales",
                    "descriptionHtml": "<p>Quota carrying role.</p>",
                },
                {
                    "id": "22222222-2222-2222-2222-222222222222",
                    "title": "Engineering Intern, Security Platforms",
                    "descriptionHtml": "<p>You will fix real bugs.</p>",
                },
            ]
        }
    )

    def test_resolve_carries_the_posting_id(self) -> None:
        resolved = _resolve("https://jobs.ashbyhq.com/acme/22222222-2222-2222-2222-222222222222")
        assert resolved is not None
        api_url, kind, hint = resolved
        assert kind == "ashby"
        assert hint == "22222222-2222-2222-2222-222222222222"
        assert api_url.endswith("/acme")

    def test_the_named_posting_is_unpacked_not_the_first(self) -> None:
        title, text = _unpack("ashby", self.BOARD, "22222222-2222-2222-2222-222222222222")
        assert title == "Engineering Intern, Security Platforms"
        assert "real bugs" in text

    def test_a_posting_missing_from_the_board_is_an_error_not_a_wrong_answer(self) -> None:
        with pytest.raises(KeyError):
            _unpack("ashby", self.BOARD, "33333333-3333-3333-3333-333333333333")


class TestNewBoards:
    def test_eightfold_resolves(self) -> None:
        resolved = _resolve("https://qualcomm.eightfold.ai/careers/job/446722470696")
        assert resolved is not None
        assert resolved[1] == "eightfold"
        assert "446722470696" in resolved[0]

    def test_icims_resolves_and_asks_for_the_iframe(self) -> None:
        resolved = _resolve("https://careers-dewberry.icims.com/jobs/18352/job")
        assert resolved is not None
        assert resolved[1] == "icims"
        assert "in_iframe=1" in resolved[0]


class TestAbbreviationsDoNotHideBlockers:
    """A full stop inside "U.S." is not the end of a requirement."""

    def test_sentences_survive_an_abbreviation(self) -> None:
        text = "Work in the U.S. without sponsorship. Next one here. Dr. Smith leads it."
        assert split_sentences(text) == [
            "Work in the U.S. without sponsorship.",
            "Next one here.",
            "Dr. Smith leads it.",
        ]

    def test_an_initial_does_not_end_a_sentence(self) -> None:
        assert split_sentences("The team lead is J. Smith and she reviews every change.") == [
            "The team lead is J. Smith and she reviews every change."
        ]

    def test_the_requirement_split_by_us_now_blocks(self) -> None:
        # Verbatim shape of a real posting that screened as eligible before.
        text = PREAMBLE + "Must be legally authorized to work in the U.S. without sponsorship."
        verdict = screen_text(text)
        assert verdict.status is Status.BLOCKED
        assert verdict.blockers

    def test_the_quote_keeps_the_abbreviation_readable(self) -> None:
        text = PREAMBLE + "Must be legally authorized to work in the U.S. without sponsorship."
        _, quote = screen_text(text).blockers[0]
        assert "U.S." in quote
