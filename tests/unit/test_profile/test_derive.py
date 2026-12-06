"""Tests for deriving form answers from the profile.

The structured half of an application is employer, job title, start and end
month and year, degree type, field of study, graduation date, repeated per
job and per degree. All of it already sits in profile.yaml, and retyping it
into a second file is how the two drift apart.

Two things here are load-bearing. A value has to arrive in the shape the
control wants, because a date in the wrong shape is rejected and then reads
as a missing answer. And a block the profile does not have must come back
empty rather than falling through to the block before it, since three
identical employers on one application is worse than two blank ones.
"""

from __future__ import annotations

import pytest

from job_sentinel.profile.answers import AnswerBank, AnswerField, FieldKind
from job_sentinel.profile.derive import (
    DERIVED_NOTE,
    derive_fields,
    index_of,
    indexed_label,
    merge_derived,
    split_degree,
    split_month_year,
)
from job_sentinel.profile.models import Basics, Education, Experience, Profile


@pytest.fixture
def profile() -> Profile:
    return Profile(
        basics=Basics(
            name="Harshit Wandhare",
            email="someone@example.edu",
            phone="+1 (945) 396-5740",
            location="Richardson, TX",
        ),
        experience=[
            Experience(
                company="UT Dallas Office of Information Technology",
                role="Student Assistant, Identity and Access Management",
                location="Richardson, TX",
                start="Aug 2026",
                end="Present",
                bullets=["Design and maintain RBAC role hierarchies."],
            ),
            Experience(
                company="Yosemite Crew",
                role="Product Engineer",
                location="Remote",
                start="Oct 2025",
                end="Jul 2026",
                bullets=["Owned the full stack of an animal-health platform."],
            ),
        ],
        education=[
            Education(
                institution="The University of Texas at Dallas",
                degree="Master of Science in Computer Science (Intelligent Systems track)",
                location="Richardson, TX",
                start="Aug 2026",
                end="May 2028",
            ),
            Education(
                institution="University of Mumbai",
                degree="Bachelor of Engineering in Computer Engineering",
                location="Mumbai, India",
                start="Aug 2019",
                end="May 2023",
            ),
        ],
    )


def by_id(fields: list[AnswerField]) -> dict[str, AnswerField]:
    return {f.id: f for f in fields}


# ── dates, in every shape a form asks for ───────────────────────────────────


def test_a_month_and_year_split_out() -> None:
    assert split_month_year("Aug 2026") == ("August", "2026")
    assert split_month_year("October 2025") == ("October", "2025")


def test_a_current_role_has_no_end_date() -> None:
    # "Present" typed into a year box is a rejected value that then reads as
    # a field the filler failed on.
    for word in ("Present", "current", "Now", "ongoing"):
        assert split_month_year(word) == ("", "")


def test_an_unparsable_date_gives_empty_parts_rather_than_guessing() -> None:
    assert split_month_year("") == ("", "")
    assert split_month_year("sometime soon") == ("", "")


def test_a_year_alone_still_yields_the_year() -> None:
    assert split_month_year("2026") == ("", "2026")


def test_a_date_is_offered_in_the_shapes_forms_accept(profile: Profile) -> None:
    graduation = by_id(derive_fields(profile))["graduation_date_1"]
    assert graduation.value == "2028-05-01"
    assert "05/2028" in graduation.options
    assert "May 2028" in graduation.options


# ── degrees ─────────────────────────────────────────────────────────────────


def test_a_degree_splits_into_a_type_and_a_subject() -> None:
    assert split_degree("Master of Science in Computer Science") == (
        "Master's Degree",
        "Computer Science",
    )


def test_a_parenthesised_track_is_not_part_of_the_field_of_study() -> None:
    # A form's field-of-study list will not contain "(Intelligent Systems
    # track)", so leaving it in means nothing matches.
    _, subject = split_degree("Master of Science in Computer Science (Intelligent Systems track)")
    assert subject == "Computer Science"


def test_a_bachelors_is_not_read_as_a_masters() -> None:
    assert split_degree("Bachelor of Engineering in Computer Engineering")[0] == "Bachelor's Degree"


def test_an_unknown_degree_wording_yields_no_type_rather_than_a_wrong_one() -> None:
    kind, subject = split_degree("Advanced Certificate in Widgetry")
    assert kind == ""
    assert subject == "Widgetry"


def test_the_degree_type_carries_the_wordings_a_dropdown_might_use(profile: Profile) -> None:
    options = by_id(derive_fields(profile))["degree_type_1"].options
    for wording in ("Master's Degree", "Masters", "MS"):
        assert wording in options


# ── one block per job and per degree ────────────────────────────────────────


def test_each_job_gets_its_own_numbered_answers(profile: Profile) -> None:
    fields = by_id(derive_fields(profile))
    assert fields["employer_1"].value == "UT Dallas Office of Information Technology"
    assert fields["employer_2"].value == "Yosemite Crew"
    assert fields["job_title_2"].value == "Product Engineer"


def test_the_current_job_is_block_one(profile: Profile) -> None:
    # Forms ask for the most recent first, and the profile is stored that way.
    assert by_id(derive_fields(profile))["job_current_1"].value == "Yes"
    assert by_id(derive_fields(profile))["job_current_2"].value == "No"


def test_a_current_job_has_no_end_year_field(profile: Profile) -> None:
    assert "job_end_year_1" not in by_id(derive_fields(profile))
    assert by_id(derive_fields(profile))["job_end_year_2"].value == "2026"


def test_each_degree_gets_its_own_numbered_answers(profile: Profile) -> None:
    fields = by_id(derive_fields(profile))
    assert fields["school_1"].value == "The University of Texas at Dallas"
    assert fields["degree_type_2"].value == "Bachelor's Degree"
    assert fields["field_of_study_2"].value == "Computer Engineering"


def test_more_blocks_than_the_profile_has_are_not_invented(profile: Profile) -> None:
    fields = by_id(derive_fields(profile, max_blocks=4))
    assert "employer_3" not in fields
    assert "school_3" not in fields


def test_the_block_count_is_capped(profile: Profile) -> None:
    assert "employer_2" not in by_id(derive_fields(profile, max_blocks=1))


def test_a_name_splits_into_first_and_last(profile: Profile) -> None:
    fields = by_id(derive_fields(profile))
    assert fields["first_name"].value == "Harshit"
    assert fields["last_name"].value == "Wandhare"
    assert fields["full_name"].value == "Harshit Wandhare"


def test_an_empty_profile_derives_nothing_rather_than_blanks() -> None:
    assert derive_fields(Profile()) == []


def test_a_field_with_no_value_is_not_stored(profile: Profile) -> None:
    # An answer of "" would fill a box with nothing and report it as done.
    assert all(str(f.value).strip() for f in derive_fields(profile))


# ── reading the block number off a label ────────────────────────────────────


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Employer", 1),
        ("Employer 2", 2),
        ("Employer #3", 3),
        ("Company Name (2)", 2),
        ("Employer - 4", 4),
        ("2nd Employer", 2),
        ("3rd employer", 3),
    ],
)
def test_a_numbered_label_names_its_block(label: str, expected: int) -> None:
    assert index_of(label) == expected


def test_an_unnumbered_label_is_the_first_block() -> None:
    # There is no zeroth employer, so an unnumbered question is block one.
    assert index_of("Job Title") == 1
    assert index_of("") == 1


def test_a_year_in_a_label_is_not_read_as_a_block_number() -> None:
    # "Graduation year 2028" would otherwise ask for block 2028.
    assert index_of("Graduation year 2028") == 1


def test_the_position_names_the_block_when_the_label_does_not() -> None:
    assert indexed_label("Job Title", 1) == "Job Title"
    assert indexed_label("Job Title", 3) == "Job Title 3"


# ── looking a repeated question up ──────────────────────────────────────────


@pytest.fixture
def bank(profile: Profile) -> AnswerBank:
    merged, _, _ = merge_derived(AnswerBank(), derive_fields(profile))
    return merged


def test_the_first_occurrence_answers_from_the_plain_field(bank: AnswerBank) -> None:
    found = bank.find_repeated("Employer", 1)
    assert found is not None
    assert found.value == "UT Dallas Office of Information Technology"


def test_the_second_occurrence_answers_from_the_second_block(bank: AnswerBank) -> None:
    # This is the case Workday creates: the same label three times over.
    found = bank.find_repeated("Employer", 2)
    assert found is not None
    assert found.value == "Yosemite Crew"


def test_a_numbered_label_beats_its_position(bank: AnswerBank) -> None:
    # A form writing "Employer 2" means the second employer wherever on the
    # page it happens to appear.
    found = bank.find_repeated("Employer 2", 1)
    assert found is not None
    assert found.value == "Yosemite Crew"


def test_a_block_the_profile_does_not_have_comes_back_empty(bank: AnswerBank) -> None:
    # Falling back to block one would put the current job in every employer
    # box on the form.
    assert bank.find_repeated("Employer", 9) is None


def test_an_ordinary_question_is_unaffected_by_the_count(bank: AnswerBank) -> None:
    found = bank.find_repeated("Email address", 1)
    assert found is not None
    assert found.value == "someone@example.edu"


# ── regenerating is safe ────────────────────────────────────────────────────


def test_merging_reports_what_it_did(profile: Profile) -> None:
    bank, added, replaced = merge_derived(AnswerBank(), derive_fields(profile))
    assert added == len(bank.fields)
    assert replaced == 0


def test_rerunning_refreshes_derived_fields_rather_than_duplicating(profile: Profile) -> None:
    bank, _, _ = merge_derived(AnswerBank(), derive_fields(profile))
    before = len(bank.fields)
    bank, added, replaced = merge_derived(bank, derive_fields(profile))
    assert added == 0
    assert replaced == before
    assert len(bank.fields) == before


def test_a_hand_written_answer_is_never_overwritten(profile: Profile) -> None:
    # The whole point of the marker. Someone corrected an employer name by
    # hand, or a form taught the bank a wording, and regenerating must not
    # throw that away.
    bank = AnswerBank(
        fields=[
            AnswerField(
                id="employer_1",
                match=["employer"],
                kind=FieldKind.TEXT,
                value="A name I fixed myself",
            )
        ]
    )
    bank, _, _ = merge_derived(bank, derive_fields(profile))
    kept = next(f for f in bank.fields if f.id == "employer_1")
    assert kept.value == "A name I fixed myself"


def test_a_derived_answer_says_where_it_came_from(profile: Profile) -> None:
    assert all(f.note == DERIVED_NOTE for f in derive_fields(profile))
