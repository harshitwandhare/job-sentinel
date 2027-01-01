"""Tests for the The Muse source."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx
import respx

from job_sentinel.sources.base import JobQuery
from job_sentinel.sources.themuse import TheMuseSource

_SAMPLE = {
    "results": [
        {
            "id": 1001,
            "name": "Data Engineer",
            "publication_date": "2026-06-05T00:00:00Z",
            "company": {"name": "Data Co"},
            "locations": [{"name": "New York, NY"}],
            "levels": [{"name": "Mid Level"}],
            "refs": {"landing_page": "https://themuse.com/jobs/1001"},
            "contents": "We need a data engineer with Python skills.",
        }
    ],
    "total": 1,
    "page": 0,
    "page_size": 20,
}


@respx.mock
def test_themuse_parses_job() -> None:
    respx.get("https://www.themuse.com/api/public/jobs").mock(
        return_value=httpx.Response(200, json=_SAMPLE)
    )

    source = TheMuseSource()
    results = source.search(JobQuery(keywords="data"))

    assert len(results) == 1
    job = results[0]
    assert job.posting_id == "themuse:1001"
    assert job.title == "Data Engineer"
    assert job.employer == "Data Co"
    assert job.location == "New York, NY"
    assert job.job_type == "Mid Level"
    # Host-anchored check (not a substring) so a URL like evil.com/themuse.com
    # can't pass — also clears CodeQL's incomplete-URL-sanitization rule.
    assert urlparse(job.portal_url).hostname in {"themuse.com", "www.themuse.com"}


@respx.mock
def test_themuse_no_results_returns_empty() -> None:
    respx.get("https://www.themuse.com/api/public/jobs").mock(
        return_value=httpx.Response(200, json={"results": [], "total": 0})
    )

    source = TheMuseSource()
    results = source.search(JobQuery())
    assert results == []


@respx.mock
def test_themuse_handles_http_error() -> None:
    respx.get("https://www.themuse.com/api/public/jobs").mock(return_value=httpx.Response(429))

    source = TheMuseSource()
    assert source.search(JobQuery()) == []


@respx.mock
def test_themuse_keyword_filter() -> None:
    """Jobs not matching the keyword should be excluded."""
    respx.get("https://www.themuse.com/api/public/jobs").mock(
        return_value=httpx.Response(200, json=_SAMPLE)
    )

    source = TheMuseSource()
    results = source.search(JobQuery(keywords="design"))
    assert results == []


@respx.mock
def test_themuse_sends_key_location_and_level_params() -> None:
    route = respx.get("https://www.themuse.com/api/public/jobs").mock(
        return_value=httpx.Response(200, json=_SAMPLE)
    )

    TheMuseSource(api_key="abc123").search(JobQuery(location="Dallas, TX", seniority="Entry Level"))

    params = route.calls.last.request.url.params
    assert params["api_key"] == "abc123"
    assert params["location"] == "Dallas, TX"
    assert params["level"] == "Entry Level"


@respx.mock
def test_themuse_stops_paging_once_total_is_reached() -> None:
    """With 25 jobs in total, page 0 and page 1 are fetched and page 2 never is."""

    def _page(first_id: int, count: int) -> dict:
        return {
            "results": [
                {
                    "id": first_id + i,
                    "name": f"Engineer {first_id + i}",
                    "company": {"name": "Co"},
                    "locations": [{"name": "Remote"}],
                    "levels": [{"name": "Entry Level"}],
                    "refs": {"landing_page": f"https://themuse.com/jobs/{first_id + i}"},
                    "contents": "",
                }
                for i in range(count)
            ],
            "total": 25,
        }

    route = respx.get("https://www.themuse.com/api/public/jobs").mock(
        side_effect=[
            httpx.Response(200, json=_page(1, 20)),
            httpx.Response(200, json=_page(21, 5)),
            httpx.Response(200, json=_page(100, 20)),
        ]
    )

    results = TheMuseSource().search(JobQuery(limit=100))

    assert len(results) == 25
    assert route.call_count == 2
