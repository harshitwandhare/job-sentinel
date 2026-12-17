"""Tests for the Himalayas source."""

from __future__ import annotations

import httpx
import respx

from job_sentinel.sources.base import JobQuery
from job_sentinel.sources.himalayas import HimalayasSource

_SAMPLE = {
    "jobs": [
        {
            "guid": "https://himalayas.app/companies/remote-startup/jobs/backend-engineer",
            "title": "Backend Engineer",
            "companyName": "Remote Startup",
            "employmentType": "Full Time",
            "pubDate": 1717200000,
            "locationRestrictions": ["Canada", "United States"],
            "applicationLink": "https://himalayas.app/companies/remote-startup/jobs/backend-engineer",
            "excerpt": "Build scalable backends.",
            "minSalary": 90000,
            "maxSalary": 130000,
            "currency": "USD",
        }
    ]
}


@respx.mock
def test_himalayas_parses_job() -> None:
    respx.get("https://himalayas.app/jobs/api/search").mock(
        return_value=httpx.Response(200, json=_SAMPLE)
    )

    source = HimalayasSource()
    results = source.search(JobQuery())

    assert len(results) == 1
    job = results[0]
    assert job.posting_id == "himalayas:remote-startup:backend-engineer"
    assert job.title == "Backend Engineer"
    assert job.employer == "Remote Startup"
    assert job.raw_data.get("is_remote") is True
    assert "90,000" in job.raw_data.get("salary_text", "")
    assert job.posted_date == "2024-06-01"
    assert job.location == "Canada, United States"
    assert job.job_type == "Full Time"


@respx.mock
def test_himalayas_missing_fields_handled() -> None:
    minimal = {"jobs": [{"title": "Dev"}]}
    respx.get("https://himalayas.app/jobs/api/search").mock(
        return_value=httpx.Response(200, json=minimal)
    )

    source = HimalayasSource()
    results = source.search(JobQuery())
    assert len(results) == 1
    assert results[0].employer == ""
    assert results[0].posted_date == ""
    assert results[0].location == "Worldwide"


@respx.mock
def test_himalayas_handles_error() -> None:
    respx.get("https://himalayas.app/jobs/api/search").mock(return_value=httpx.Response(500))

    assert HimalayasSource().search(JobQuery()) == []


@respx.mock
def test_himalayas_sends_query_params() -> None:
    route = respx.get("https://himalayas.app/jobs/api/search").mock(
        return_value=httpx.Response(200, json={"jobs": []})
    )

    source = HimalayasSource()
    source.search(JobQuery(keywords="python", location="US", seniority="senior"))

    assert route.called
    sent = route.calls[0].request
    assert b"python" in sent.url.query
    assert b"US" in sent.url.query
    assert b"senior" in sent.url.query


@respx.mock
def test_himalayas_limit_respected() -> None:
    many = [{"title": f"Role {i}", "companyName": "Co"} for i in range(15)]
    respx.get("https://himalayas.app/jobs/api/search").mock(
        return_value=httpx.Response(200, json={"jobs": many})
    )

    results = HimalayasSource().search(JobQuery(limit=5))
    assert len(results) == 5
