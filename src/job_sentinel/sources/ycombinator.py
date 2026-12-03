"""
sources/ycombinator.py
──────────────────────
JobSource for Y Combinator's public jobs board (https://ycombinator.com/jobs).

No key, no login. The page is an Inertia.js app that ships every listing as
JSON inside a ``data-page`` attribute, so there is no need to drive a browser
or parse rendered markup: read the attribute and the payload is already
structured, with salary, equity, minimum experience and the company's visa
stance on each row.

Worth having because YC companies rarely appear on the student aggregators.
They post to their own board and to Work at a Startup, and both are invisible
to a Greenhouse or Lever sweep.

Endpoint: GET https://www.ycombinator.com/jobs/role/<role>?page=<n>
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

from loguru import logger

from job_sentinel.sources.base import JobPosting, JobQuery, JobSource

#: YC groups postings under a handful of role slugs. Engineering first.
DEFAULT_ROLES: tuple[str, ...] = (
    "software-engineer",
    "machine-learning",
    "devops",
    "data-science",
)

_DATA_PAGE = re.compile(r'data-page="(.*?)"\s*>', re.S)


class YCombinatorSource(JobSource):
    """Y Combinator jobs board — startups, no key required."""

    SOURCE_ID = "ycombinator"
    LABEL = "Y Combinator"
    requires_key = False
    is_scraper = False
    default_enabled = True
    homepage = "https://www.ycombinator.com/jobs"

    _BASE = "https://www.ycombinator.com/jobs/role/{role}?page={page}"
    _MAX_PAGES = 5

    def search(self, query: JobQuery) -> list[JobPosting]:
        keywords = query.keywords.lower()
        results: list[JobPosting] = []
        seen: set[int] = set()

        with self._client() as client:
            for role in DEFAULT_ROLES:
                for page in range(1, self._MAX_PAGES + 1):
                    url = self._BASE.format(role=role, page=page)
                    try:
                        resp = client.get(url)
                        resp.raise_for_status()
                        postings = self._extract(resp.text)
                    except Exception as exc:
                        logger.warning("ycombinator: {} page {} failed — {}", role, page, exc)
                        break
                    if not postings:
                        break

                    fresh = 0
                    for item in postings:
                        job_id = item.get("id")
                        if not isinstance(job_id, int) or job_id in seen:
                            continue
                        seen.add(job_id)
                        fresh += 1
                        posting = self._to_posting(item)
                        if keywords and keywords not in self._haystack(item):
                            continue
                        results.append(posting)
                        if len(results) >= query.limit:
                            return results
                    # A page that adds nothing new means the board has looped.
                    if fresh == 0:
                        break

        return results

    # ── internals ────────────────────────────────────────────────────────────

    @staticmethod
    def _extract(markup: str) -> list[dict[str, Any]]:
        """Pull the jobPostings array out of the Inertia data-page payload."""
        match = _DATA_PAGE.search(markup)
        if not match:
            return []
        try:
            payload = json.loads(html.unescape(match.group(1)))
        except json.JSONDecodeError:
            return []
        props = payload.get("props")
        if not isinstance(props, dict):
            return []
        postings = props.get("jobPostings")
        return postings if isinstance(postings, list) else []

    @staticmethod
    def _haystack(item: dict[str, Any]) -> str:
        skills = item.get("skills")
        parts = [
            str(item.get("title", "")),
            str(item.get("companyName", "")),
            str(item.get("companyOneLiner", "")),
            " ".join(str(s) for s in skills) if isinstance(skills, list) else "",
        ]
        return " ".join(parts).lower()

    def _to_posting(self, item: dict[str, Any]) -> JobPosting:
        # "San Francisco, CA, US / New York, NY, US" is one string on YC.
        location = " / ".join(
            part.strip() for part in str(item.get("location", "")).split("/") if part.strip()
        )
        skills = item.get("skills")
        path = str(item.get("url", ""))
        return self._posting(
            native_id=str(item.get("id", "")),
            title=str(item.get("title", "")),
            employer=str(item.get("companyName", "")),
            location=location,
            job_type=str(item.get("type", "")),
            apply_url="https://www.ycombinator.com" + path if path else "",
            description_snippet=str(item.get("companyOneLiner", "")),
            salary_text=str(item.get("salaryRange", "")),
            is_remote="remote" in location.lower(),
            tags=[str(s) for s in skills] if isinstance(skills, list) else [],
            extra={
                "batch": item.get("companyBatchName", ""),
                "equity": item.get("equityRange", ""),
                "min_experience": item.get("minExperience", ""),
                # YC's own wording, kept verbatim. "US citizen/visa only"
                # means existing authorisation, not citizenship, so it is
                # reported rather than treated as a blocker here.
                "visa": item.get("visa", ""),
            },
        )
