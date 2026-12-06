"""Tests for picking a resume variant per posting.

The case that drove the scoring is the last one here: a backend posting whose
body says "machine learning is a plus". Every posting's description mentions
the whole stack, so weighting the body equally with the title sends ordinary
software roles the wrong resume, and nobody notices until the applications
have already gone.
"""

from __future__ import annotations

import pytest

from job_sentinel.profile.answers import AnswerBank

AI = "ai.pdf"
SWE = "swe.pdf"


@pytest.fixture
def bank() -> AnswerBank:
    return AnswerBank(
        resume_default=SWE,
        resume_routing=[
            {"match": ["machine learning", "deep learning", "applied scientist"], "file": AI},
            {"match": ["software engineer", "backend", "frontend"], "file": SWE},
        ],
    )


# ── the ordinary cases ──────────────────────────────────────────────────────


def test_a_title_keyword_picks_its_variant(bank: AnswerBank) -> None:
    route = bank.route_resume("Machine Learning Engineer Intern")
    assert route.file == AI
    assert route.confident is True
    assert "machine learning" in route.reason


def test_the_reason_names_what_matched(bank: AnswerBank) -> None:
    # The reason is shown before the resume is attached, so it has to say
    # something a human can check rather than just "AI".
    route = bank.route_resume("Backend Engineer Intern")
    assert route.matched == ["backend"]
    assert route.reason == "matched backend in the title"


def test_routing_is_case_and_punctuation_insensitive(bank: AnswerBank) -> None:
    assert bank.route_resume("SOFTWARE ENGINEER, Intern *").file == SWE


# ── the case the weighting exists for ───────────────────────────────────────


def test_a_body_mention_does_not_outvote_the_title(bank: AnswerBank) -> None:
    route = bank.route_resume(
        "Backend Engineer Intern",
        "Experience with machine learning is a plus.",
    )
    assert route.file == SWE
    assert route.confident is True


def test_a_body_keyword_still_routes_when_the_title_says_nothing(bank: AnswerBank) -> None:
    # A title like "Technical Intern" carries no signal, and the body is then
    # the only evidence there is.
    route = bank.route_resume("Technical Intern", "You will train deep learning models.")
    assert route.file == AI
    assert "description" in route.reason


def test_a_title_hit_beats_a_pile_of_body_hits(bank: AnswerBank) -> None:
    route = bank.route_resume(
        "Frontend Engineer Intern",
        "machine learning machine learning deep learning",
    )
    assert route.file == SWE


def test_a_mixed_title_goes_to_the_more_specific_variant(bank: AnswerBank) -> None:
    # "Software Engineer Intern, Machine Learning" hits both rules in the
    # title. Scoring, not file order, has to settle it.
    route = bank.route_resume("Software Engineer Intern, Machine Learning and Deep Learning")
    assert route.file == AI


# ── ties and misses ─────────────────────────────────────────────────────────


def test_an_exact_tie_is_reported_rather_than_flipped(bank: AnswerBank) -> None:
    route = bank.route_resume("Machine Learning and Backend Intern")
    assert route.ambiguous is True
    assert route.confident is False
    assert route.file == SWE  # the declared default broke it
    assert "equally" in route.reason


def test_nothing_matching_falls_back_to_the_declared_default(bank: AnswerBank) -> None:
    route = bank.route_resume("Quantitative Trader Intern")
    assert route.file == SWE
    assert route.fallback is True
    assert route.confident is False


def test_a_miss_with_no_default_returns_nothing_rather_than_guessing() -> None:
    # Handing back whichever rule happens to be first is how a posting
    # silently gets the wrong resume.
    bare = AnswerBank(resume_routing=[{"match": ["machine learning"], "file": AI}])
    route = bare.route_resume("Quantitative Trader Intern")
    assert route.file is None
    assert route.fallback is True
    assert "no default" in route.reason


def test_a_bank_with_no_rules_at_all_does_not_raise() -> None:
    route = AnswerBank().route_resume("Anything")
    assert route.file is None
    assert route.confident is False


def test_an_empty_title_is_a_miss_not_a_crash(bank: AnswerBank) -> None:
    assert bank.route_resume("").fallback is True


def test_a_rule_without_a_file_is_ignored() -> None:
    bank = AnswerBank(
        resume_default=SWE,
        resume_routing=[
            {"match": ["machine learning"]},
            {"match": ["machine learning"], "file": AI},
        ],
    )
    assert bank.route_resume("Machine Learning Intern").file == AI


def test_an_empty_trigger_phrase_does_not_match_everything() -> None:
    # A blank entry in the match list used to score on every posting.
    bank = AnswerBank(resume_default=SWE, resume_routing=[{"match": ["", "   "], "file": AI}])
    assert bank.route_resume("Backend Engineer").fallback is True


def test_short_triggers_match_on_word_boundaries() -> None:
    # A rule written to catch "ai" must not fire on "chair" or "said".
    bank = AnswerBank(resume_default=SWE, resume_routing=[{"match": ["ai"], "file": AI}])
    assert bank.route_resume("Chair Design Intern").fallback is True
    assert bank.route_resume("AI Engineer Intern").file == AI


# ── paths ───────────────────────────────────────────────────────────────────


def test_resume_root_resolves_the_routed_file(tmp_path) -> None:
    bank = AnswerBank(
        resume_root=str(tmp_path),
        resume_routing=[{"match": ["machine learning"], "file": AI}],
    )
    assert bank.resume_path_for("Machine Learning Intern") == tmp_path / AI


def test_no_resume_root_means_no_path_rather_than_a_guessed_one() -> None:
    bank = AnswerBank(resume_routing=[{"match": ["machine learning"], "file": AI}])
    assert bank.resume_path_for("Machine Learning Intern") is None
