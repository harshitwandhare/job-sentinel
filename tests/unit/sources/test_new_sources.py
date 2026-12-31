"""The sources added for startup and LinkedIn coverage.

Every response here is a trimmed copy of the real payload shape, so a schema
change upstream shows up as a failing test rather than an empty result list.
"""

from __future__ import annotations

import html
import json
from typing import TYPE_CHECKING

import httpx
import respx

from job_sentinel.sources.base import JobQuery, keywords_match
from job_sentinel.sources.jobicy import JobicySource
from job_sentinel.sources.linkedin_guest import LinkedInGuestSource
from job_sentinel.sources.registry import get_source, list_sources
from job_sentinel.sources.ycombinator import YCombinatorSource

if TYPE_CHECKING:
    import pytest


def _yc_page(postings: list[dict[str, object]]) -> str:
    payload = json.dumps({"props": {"jobPostings": postings}})
    return f'<div id="app" data-page="{html.escape(payload, quote=True)}"></div>'


YC_JOB = {
    "id": 123665,
    "title": "Software Engineer Intern",
    "url": "/companies/acme/jobs/abc-software-engineer-intern",
    "location": "San Francisco, CA, US / New York, NY, US",
    "type": "Intern",
    "salaryRange": "$8K - $10K per month",
    "equityRange": "0.01%",
    "minExperience": "None",
    "visa": "US citizen/visa only",
    "skills": ["TypeScript", "Python"],
    "companyName": "Acme",
    "companyBatchName": "W24",
    "companyOneLiner": "Payments for small clinics",
}


class TestYCombinator:
    @respx.mock
    def test_reads_the_inertia_payload(self) -> None:
        respx.get(url__startswith="https://www.ycombinator.com/jobs/role/").mock(
            return_value=httpx.Response(200, text=_yc_page([YC_JOB]))
        )
        results = YCombinatorSource().search(JobQuery(keywords="", limit=5))

        assert len(results) == 1
        job = results[0]
        assert job.title == "Software Engineer Intern"
        assert job.employer == "Acme"
        assert job.location == "San Francisco, CA, US / New York, NY, US"
        assert job.portal_url.startswith("https://www.ycombinator.com/companies/acme/")
        assert job.raw_data["batch"] == "W24"
        assert job.raw_data["visa"] == "US citizen/visa only"

    @respx.mock
    def test_a_page_without_the_attribute_is_not_a_crash(self) -> None:
        respx.get(url__startswith="https://www.ycombinator.com/jobs/role/").mock(
            return_value=httpx.Response(200, text="<html><body>nothing here</body></html>")
        )
        assert YCombinatorSource().search(JobQuery(limit=5)) == []

    @respx.mock
    def test_keywords_filter_on_title_company_and_skills(self) -> None:
        respx.get(url__startswith="https://www.ycombinator.com/jobs/role/").mock(
            return_value=httpx.Response(200, text=_yc_page([YC_JOB]))
        )
        assert YCombinatorSource().search(JobQuery(keywords="typescript", limit=5))
        assert YCombinatorSource().search(JobQuery(keywords="fortran", limit=5)) == []

    @respx.mock
    def test_the_same_posting_on_two_pages_is_returned_once(self) -> None:
        respx.get(url__startswith="https://www.ycombinator.com/jobs/role/").mock(
            return_value=httpx.Response(200, text=_yc_page([YC_JOB]))
        )
        assert len(YCombinatorSource().search(JobQuery(limit=20))) == 1

    @respx.mock
    def test_city_pages_add_engineering_rows_only(self) -> None:
        base = "https://www.ycombinator.com/jobs/role/software-engineer"
        seattle = [
            {**YC_JOB, "id": 2, "role": "eng"},
            {**YC_JOB, "id": 3, "role": "sales", "title": "Account Executive"},
        ]
        respx.get(base + "/seattle").mock(return_value=httpx.Response(200, text=_yc_page(seattle)))
        # One broken page must not cost the ones after it.
        respx.get(base + "/remote").mock(return_value=httpx.Response(500))
        respx.get(url__startswith=base).mock(
            return_value=httpx.Response(200, text=_yc_page([{**YC_JOB, "id": 1, "role": "eng"}]))
        )
        results = YCombinatorSource().search(JobQuery(limit=20))

        assert [job.posting_id for job in results] == ["ycombinator:1", "ycombinator:2"]


JOBICY_PAYLOAD = {
    "jobs": [
        {
            "id": 98765,
            "jobTitle": "Backend Engineer Intern",
            "companyName": "Globex",
            "jobGeo": "USA",
            "jobType": ["internship"],
            "jobIndustry": ["engineering"],
            "pubDate": "2026-12-01 09:00:00",
            "url": "https://jobicy.com/jobs/98765",
            "jobExcerpt": "Work on our Python API.",
            "annualSalaryMin": "60000",
        }
    ]
}


class TestJobicy:
    @respx.mock
    def test_maps_a_posting(self) -> None:
        respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(200, json=JOBICY_PAYLOAD)
        )
        results = JobicySource().search(JobQuery(location="United States", limit=5))

        assert len(results) == 1
        job = results[0]
        assert job.title == "Backend Engineer Intern"
        assert job.employer == "Globex"
        assert job.raw_data["is_remote"] is True

    @respx.mock
    def test_a_multi_word_query_matches_word_by_word(self) -> None:
        job = {**JOBICY_PAYLOAD["jobs"][0], "jobTitle": "Backend Engineering Intern"}
        respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(200, json={"jobs": [job]})
        )
        results = JobicySource().search(JobQuery(keywords="backend engineer intern", limit=5))

        assert [r.title for r in results] == ["Backend Engineering Intern"]

    @respx.mock
    def test_entities_in_names_are_decoded(self) -> None:
        job = {
            **JOBICY_PAYLOAD["jobs"][0],
            "jobTitle": "QA &#038; Release Intern",
            "companyName": "hims &#038; hers",
        }
        respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(200, json={"jobs": [job]})
        )
        results = JobicySource().search(JobQuery(keywords="hims & hers", limit=5))

        assert [(r.title, r.employer) for r in results] == [("QA & Release Intern", "hims & hers")]

    @respx.mock
    def test_us_location_asks_for_the_usa_geo_slug(self) -> None:
        route = respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(200, json={"jobs": []})
        )
        JobicySource().search(JobQuery(location="United States", limit=5))
        assert "geo=usa" in str(route.calls[0].request.url)

    @respx.mock
    def test_an_upstream_error_returns_nothing_rather_than_raising(self) -> None:
        respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(503)
        )
        assert JobicySource().search(JobQuery(limit=5)) == []

    @respx.mock
    def test_the_same_posting_in_two_industries_is_returned_once(self) -> None:
        respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(200, json=JOBICY_PAYLOAD)
        )
        results = JobicySource().search(JobQuery(limit=10))

        assert len(results) == 1

    @respx.mock
    def test_a_failing_industry_does_not_hide_the_other(self) -> None:
        respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json=JOBICY_PAYLOAD)]
        )
        results = JobicySource().search(JobQuery(limit=10))

        assert [r.title for r in results] == ["Backend Engineer Intern"]

    @respx.mock
    def test_the_limit_stops_the_search(self) -> None:
        jobs = [{**JOBICY_PAYLOAD["jobs"][0], "id": n} for n in range(1, 6)]
        route = respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(200, json={"jobs": jobs})
        )
        results = JobicySource().search(JobQuery(limit=2))

        assert len(results) == 2
        assert route.call_count == 1

    @respx.mock
    def test_a_row_without_an_id_is_skipped(self) -> None:
        job = {k: v for k, v in JOBICY_PAYLOAD["jobs"][0].items() if k != "id"}
        respx.get(url__startswith="https://jobicy.com/api/v2/remote-jobs").mock(
            return_value=httpx.Response(200, json={"jobs": [job]})
        )

        assert JobicySource().search(JobQuery(limit=5)) == []


LI_CARD = """
<li>
  <div class="base-card" data-entity-urn="urn:li:jobPosting:4497050033">
    <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/swe-intern-4497050033?position=1">
      <span class="sr-only"> Software Engineer Intern </span>
    </a>
    <h4><a class="hidden-nested-link" href="#">Initech</a></h4>
    <span class="job-search-card__location">Austin, TX</span>
    <time datetime="2026-12-01"></time>
  </div>
</li>
"""


class TestLinkedInGuest:
    """The real source paces itself; the tests do not need to wait for it."""

    @staticmethod
    def _source() -> LinkedInGuestSource:
        source = LinkedInGuestSource()
        source._PAUSE_SECONDS = 0.0
        source._BACKOFF_SECONDS = 0.0
        return source

    @respx.mock
    def test_parses_a_guest_card(self) -> None:
        respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            side_effect=[httpx.Response(200, text=LI_CARD), httpx.Response(200, text="")]
        )
        results = self._source().search(JobQuery(keywords="intern", limit=1))

        assert len(results) == 1
        job = results[0]
        assert job.title == "Software Engineer Intern"
        assert job.employer == "Initech"
        assert job.location == "Austin, TX"
        assert job.posted_date == "2026-12-01"
        assert job.portal_url.endswith("swe-intern-4497050033")

    @respx.mock
    def test_a_throttle_returns_what_was_collected_rather_than_raising(self) -> None:
        respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            return_value=httpx.Response(429)
        )
        assert self._source().search(JobQuery(keywords="intern", limit=5)) == []

    @respx.mock
    def test_date_filter_is_sent_in_seconds(self) -> None:
        route = respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            return_value=httpx.Response(200, text="")
        )
        self._source().search(JobQuery(keywords="intern", date_posted_days=14, limit=5))
        assert "f_TPR=r1209600" in str(route.calls[0].request.url)

    @respx.mock
    def test_a_throttle_is_retried_and_the_next_attempt_is_used(self) -> None:
        route = respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            side_effect=[
                httpx.Response(429),
                httpx.Response(200, text=LI_CARD),
                httpx.Response(200, text=""),
            ]
        )
        results = self._source().search(JobQuery(keywords="intern", limit=5))

        assert [job.title for job in results] == ["Software Engineer Intern"]
        assert route.call_count == 3

    @respx.mock
    def test_a_non_throttle_error_gives_up_without_retrying(self) -> None:
        route = respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            return_value=httpx.Response(500)
        )
        assert self._source().search(JobQuery(keywords="intern", limit=5)) == []
        assert route.call_count == 1

    @respx.mock
    def test_a_network_error_returns_nothing(self) -> None:
        respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            side_effect=httpx.ConnectError("down")
        )
        assert self._source().search(JobQuery(keywords="intern", limit=5)) == []

    @respx.mock
    def test_repeated_and_titleless_cards_are_dropped(self) -> None:
        page = LI_CARD + LI_CARD + "<li><div>no title or link here</div></li>"
        respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            side_effect=[httpx.Response(200, text=page), httpx.Response(200, text="")]
        )
        results = self._source().search(JobQuery(keywords="intern", limit=5))

        assert len(results) == 1

    @respx.mock
    def test_a_card_missing_optional_fields_still_parses(self) -> None:
        card = (
            '<li><a href="https://www.linkedin.com/jobs/view/data-intern-12345?x=1">'
            '<span class="sr-only"> Data Intern </span></a></li>'
        )
        respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            side_effect=[httpx.Response(200, text=card), httpx.Response(200, text="")]
        )
        (job,) = self._source().search(JobQuery(keywords="intern", limit=5))

        assert (job.title, job.employer, job.location, job.posted_date) == (
            "Data Intern",
            "",
            "",
            "",
        )

    @respx.mock
    def test_a_cookie_from_the_environment_is_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LINKEDIN_COOKIE", "abc123")
        route = respx.get(url__startswith="https://www.linkedin.com/jobs-guest/").mock(
            return_value=httpx.Response(200, text="")
        )
        self._source().search(JobQuery(keywords="intern", limit=5))

        assert route.calls[0].request.headers["cookie"] == "li_at=abc123"

    def test_it_is_off_by_default(self) -> None:
        # LinkedIn throttles hard and the results are partial, so a user opts
        # in rather than having every run slowed down by it.
        assert LinkedInGuestSource.default_enabled is False


class TestRegistry:
    def test_the_new_sources_are_registered(self) -> None:
        for source_id in ("ycombinator", "jobicy", "linkedin_guest"):
            assert source_id in list_sources()
            assert source_id == get_source(source_id).SOURCE_ID


class TestKeywordsMatch:
    def test_every_word_must_appear_in_any_order(self) -> None:
        assert keywords_match("software engineering intern", "intern software")

    def test_a_word_stem_matches_longer_forms(self) -> None:
        assert keywords_match("software engineering intern", "software engineer intern")

    def test_a_missing_word_rejects(self) -> None:
        assert not keywords_match("software engineering intern", "software designer")

    def test_an_empty_query_matches_everything(self) -> None:
        assert keywords_match("anything", "")
        assert keywords_match("anything", "   ")
