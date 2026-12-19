"""Tests for the listing-row relevance pre-filter.

Every case here is a real title or location that came back from a live feed on
2026-12-17, when a run queued geothermal analytics and optical metrology next
to backend internships.
"""

from __future__ import annotations

import pytest

from job_sentinel.core.relevance import Relevance, is_relevant


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer Intern",
        "SDE Intern, Summer 2027",
        "Machine Learning Engineer Intern",
        "AI Engineer Intern",
        "Backend Engineer Intern",
        "Full-Stack Software Engineer Intern",
        "Software Engineer Intern - AI Platform, Autonomy",
        "Data Engineer Intern",
        "Security Engineer Intern",
        "Research Engineer Intern",
    ],
)
def test_keeps_software_and_ai_titles(title: str) -> None:
    assert is_relevant(title).relevance is Relevance.RELEVANT


@pytest.mark.parametrize(
    "title",
    [
        "Research Scientist Intern",
        "Data Science Intern",
        "ML Research Intern",
        "Computer Vision Intern",
        "Deep Learning Research Intern",
        "Middleware Intern",
        "Compiler Engineer Intern",
    ],
)
def test_keeps_research_and_data_science_titles(title: str) -> None:
    """These were dropped on a live run while Scale AI's ML Research Intern
    sat on the apply list, which is what added them to ON_DISCIPLINE."""
    assert is_relevant(title).relevance is Relevance.RELEVANT


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Optical Engineering Intern - Non Product Metrology", "off-discipline title"),
        ("Geothermal Production Analytics Engineer Intern", "off-discipline title"),
        ("Analog Mixed-Signal Integrated Circuit Design Intern", "off-discipline title"),
        ("Electrical Engineer Production Support Intern", "off-discipline title"),
        ("Failure Analysis Engineering Intern", "off-discipline title"),
        ("GIS Real Estate Intern", "off-discipline title"),
        ("Finance Intern - Finance Operations Associate", "off-discipline title"),
        ("Supply Chain & Business Intelligence Intern", "off-discipline title"),
        ("Manufacturing Software Engineer Intern", "off-discipline title"),
        ("Product Test Engineer Intern", "off-discipline title"),
    ],
)
def test_drops_off_discipline_titles(title: str, reason: str) -> None:
    verdict = is_relevant(title)
    assert verdict.relevance is Relevance.OFF_TOPIC
    assert verdict.reason == reason
    assert verdict.evidence


@pytest.mark.parametrize(
    "title",
    [
        "Senior Software Engineer",
        "Staff Backend Engineer",
        "Principal Machine Learning Engineer",
        "Engineering Manager, Platform",
        "Founding Engineer",
    ],
)
def test_drops_senior_roles(title: str) -> None:
    verdict = is_relevant(title)
    assert verdict.relevance is Relevance.OFF_TOPIC
    assert verdict.reason == "not an early-career role"


def test_drops_a_title_that_is_neither_software_nor_ai() -> None:
    verdict = is_relevant("Summer Intern - Strategic Analysis & Forecasting")
    assert verdict.relevance is Relevance.OFF_TOPIC
    assert verdict.reason == "title is not software or AI"


@pytest.mark.parametrize(
    "title",
    [
        "Forward Deployed Engineer Intern (HR Technology)",
        "Forward Deployed Software Engineer",
        "Deployment Strategist Intern",
        "Solutions Engineer Intern, Finance Products",
    ],
)
def test_priority_titles_survive_an_off_discipline_word(title: str) -> None:
    """A word like HR or Finance must not throw away an FDE role.

    This is the case that forced PRIORITY_TITLE to be checked first: these are
    among the best-matched roles available and a bare \\bHR\\b match drops them.
    """
    assert is_relevant(title).relevance is Relevance.RELEVANT


def test_drops_a_role_whose_every_location_is_foreign() -> None:
    verdict = is_relevant("Fullstack Developer Intern", locations=["Montreal, QC, Canada"])
    assert verdict.relevance is Relevance.OFF_TOPIC
    assert verdict.reason == "every location is outside the US"
    assert "Montreal" in verdict.evidence


def test_keeps_a_role_with_one_us_location_among_foreign_ones() -> None:
    verdict = is_relevant(
        "Software Engineer Intern",
        locations=["London, UK", "Austin, TX"],
    )
    assert verdict.relevance is Relevance.RELEVANT


def test_keeps_a_role_with_no_location_at_all() -> None:
    """A missing field is not an exclusion."""
    assert is_relevant("Software Engineer Intern", locations=[]).relevance is Relevance.RELEVANT


def test_keeps_remote_us_even_though_it_is_not_a_city() -> None:
    verdict = is_relevant("Backend Engineer Intern", locations=["Remote (US)"])
    assert verdict.relevance is Relevance.RELEVANT


def test_does_not_match_a_country_inside_a_longer_word() -> None:
    """\"Indiana\" and \"Indianapolis\" are not \"India\"."""
    verdict = is_relevant("Software Engineer Intern", locations=["Indianapolis, IN"])
    assert verdict.relevance is Relevance.RELEVANT


def test_an_empty_title_is_kept() -> None:
    assert is_relevant("").relevance is Relevance.RELEVANT


def test_verdict_is_truthy_only_when_relevant() -> None:
    assert is_relevant("Software Engineer Intern")
    assert not is_relevant("GIS Real Estate Intern")


class TestEmployerGate:
    """Rows a good title cannot rescue, all from the 2026-12-17 live run."""

    def test_drops_a_defense_prime_however_good_the_title(self) -> None:
        verdict = is_relevant(
            "Networking and Machine Learning Research Intern",
            employer="RTX",
            locations=["Cambridge, MA"],
        )
        assert not verdict
        assert verdict.reason == "defense employer, needs a US clearance"
        assert verdict.evidence == "RTX"

    def test_drops_a_defense_prime_with_a_priority_title(self) -> None:
        assert not is_relevant("Forward Deployed Engineer Intern", employer="Anduril")

    def test_does_not_match_a_defense_name_inside_a_longer_word(self) -> None:
        assert is_relevant("Software Engineer Intern", employer="Navalny Labs")

    def test_keeps_an_ordinary_employer(self) -> None:
        assert is_relevant("Software Engineer Intern", employer="SPS Commerce")

    def test_employer_is_optional(self) -> None:
        assert is_relevant("Software Engineer Intern")


class TestLanguageGate:
    def test_drops_a_role_that_requires_french(self) -> None:
        verdict = is_relevant("Enterprise Solutions Engineer, Channel - French")
        assert not verdict
        assert verdict.reason == "the role requires another language"

    def test_keeps_a_place_name_that_reads_as_a_language(self) -> None:
        assert is_relevant("Software Engineer Intern", locations=["Austin, TX"])


class TestHardwareTitles:
    """Titles the first version of the discipline gate let through."""

    def test_drops_a_servo_engineer(self) -> None:
        assert not is_relevant("Servo Engineer Intern", employer="Toshiba")

    def test_drops_a_test_engineer(self) -> None:
        assert not is_relevant("Test Engineer Intern", employer="Some Startup")

    def test_keeps_a_software_test_automation_role(self) -> None:
        assert is_relevant("Software Engineer Intern, Test Automation")
