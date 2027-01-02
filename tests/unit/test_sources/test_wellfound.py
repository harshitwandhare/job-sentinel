"""Tests for the Wellfound source."""

from __future__ import annotations

import json

import httpx
import respx

from job_sentinel.sources.base import JobQuery
from job_sentinel.sources.wellfound import WellfoundSource

_GQL_URL = "https://wellfound.com/graphql"

_SAMPLE_RESP = {
    "data": {
        "jobListings": {
            "startups": [
                {
                    "name": "Acme Corp",
                    "jobListings": [
                        {
                            "id": "wf-001",
                            "title": "Senior Backend Engineer",
                            "description": "Build distributed systems at scale.",
                            "jobType": "full_time",
                            "remote": True,
                            "salary": "$140k–$180k",
                            "createdAt": "2026-06-14",
                            "slug": "acme-corp-senior-backend",
                            "startupRole": {"url": "https://wellfound.com/jobs/wf-001"},
                        }
                    ],
                }
            ]
        }
    }
}


@respx.mock
def test_wellfound_parses_job() -> None:
    respx.post(_GQL_URL).mock(return_value=httpx.Response(200, json=_SAMPLE_RESP))

    source = WellfoundSource()
    results = source.search(JobQuery(keywords="backend"))

    assert len(results) == 1
    job = results[0]
    assert job.posting_id == "wellfound:wf-001"
    assert job.title == "Senior Backend Engineer"
    assert job.employer == "Acme Corp"
    assert job.raw_data.get("is_remote") is True
    assert "$140k" in job.raw_data.get("salary_text", "")


@respx.mock
def test_wellfound_empty_response() -> None:
    empty = {"data": {"jobListings": {"startups": []}}}
    respx.post(_GQL_URL).mock(return_value=httpx.Response(200, json=empty))

    assert WellfoundSource().search(JobQuery()) == []


@respx.mock
def test_wellfound_graphql_error_returns_empty() -> None:
    err = {"errors": [{"message": "Not authorized"}]}
    respx.post(_GQL_URL).mock(return_value=httpx.Response(200, json=err))

    assert WellfoundSource().search(JobQuery()) == []


@respx.mock
def test_wellfound_http_error_returns_empty() -> None:
    respx.post(_GQL_URL).mock(return_value=httpx.Response(503))

    assert WellfoundSource().search(JobQuery()) == []


@respx.mock
def test_wellfound_limit_respected() -> None:
    many_listings = [{"id": f"wf-{i}", "title": f"Role {i}", "remote": False} for i in range(20)]
    resp = {
        "data": {"jobListings": {"startups": [{"name": "BigCo", "jobListings": many_listings}]}}
    }
    respx.post(_GQL_URL).mock(return_value=httpx.Response(200, json=resp))

    results = WellfoundSource().search(JobQuery(limit=5))
    assert len(results) == 5


@respx.mock
def test_wellfound_sends_location_and_remote_filters() -> None:
    route = respx.post(_GQL_URL).mock(return_value=httpx.Response(200, json=_SAMPLE_RESP))

    WellfoundSource().search(JobQuery(keywords="backend", location="Austin", remote=True))

    body = json.loads(route.calls.last.request.content)
    assert body["variables"]["query"] == "backend"
    assert body["variables"]["locationFilter"] == "Austin"
    assert body["variables"]["remote"] is True


@respx.mock
def test_wellfound_omits_remote_filter_when_not_requested() -> None:
    route = respx.post(_GQL_URL).mock(return_value=httpx.Response(200, json=_SAMPLE_RESP))

    WellfoundSource().search(JobQuery(remote=False))

    body = json.loads(route.calls.last.request.content)
    assert "remote" not in body["variables"]
    assert "locationFilter" not in body["variables"]


@respx.mock
def test_wellfound_skips_malformed_listings_and_falls_back_to_slug_url() -> None:
    resp = {
        "data": {
            "jobListings": {
                "startups": [
                    {"name": "Broken Co", "jobListings": "not-a-list"},
                    {
                        "name": "Mixed Co",
                        "jobListings": [
                            "not-a-dict",
                            {"id": "wf-9", "title": "Engineer", "slug": "mixed-engineer"},
                        ],
                    },
                ]
            }
        }
    }
    respx.post(_GQL_URL).mock(return_value=httpx.Response(200, json=resp))

    results = WellfoundSource().search(JobQuery(location="Dallas"))

    assert len(results) == 1
    assert results[0].employer == "Mixed Co"
    assert results[0].portal_url == "https://wellfound.com/jobs/mixed-engineer"
    assert results[0].location == "Dallas"
