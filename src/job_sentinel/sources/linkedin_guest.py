"""
sources/linkedin_guest.py
─────────────────────────
JobSource for LinkedIn's unauthenticated guest job search.

Why this exists: as of December 2026 every other free LinkedIn route is shut.
JobSpy's anonymous path returns HTTP 429 from an ordinary IP, and
``linkedin-jobs-scraper`` refuses to start without a session cookie or a
Chrome profile. The guest endpoint behind LinkedIn's own public job pages
still answers without auth and returns the same cards a signed-out visitor
sees in a browser.

No login, no password, no account automation. ``LINKEDIN_COOKIE`` is optional
and only deepens results for a user who chooses to supply their own ``li_at``.

LinkedIn rate-limits aggressively, so this backs off on 429 and abandons a
query after a refusal rather than hammering. Expect partial results; that is
normal and better than nothing.

Endpoint: GET /jobs-guest/jobs/api/seeMoreJobPostings/search
"""

from __future__ import annotations

import html
import os
import re
import time

import httpx
from loguru import logger

from job_sentinel.sources.base import JobPosting, JobQuery, JobSource

_SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"

_CARD = re.compile(r"<li>(.*?)</li>", re.S)
_TITLE = re.compile(r'<span class="sr-only">\s*(.*?)\s*</span>', re.S)
_EMPLOYER = re.compile(r'hidden-nested-link"[^>]*>\s*(.*?)\s*<', re.S)
_LOCATION = re.compile(r'job-search-card__location">\s*(.*?)\s*<', re.S)
_LINK = re.compile(r'href="(https://www\.linkedin\.com/jobs/view/[^"?]+)')
_POSTED = re.compile(r'datetime="([\d-]+)"')
_JOB_ID = re.compile(r"urn:li:jobPosting:(\d+)")

#: 429 and 999 are both LinkedIn saying slow down.
_THROTTLED = (429, 999)


class LinkedInGuestSource(JobSource):
    """LinkedIn public job search, signed out."""

    SOURCE_ID = "linkedin_guest"
    LABEL = "LinkedIn (guest)"
    requires_key = False
    is_scraper = True
    default_enabled = False
    homepage = "https://www.linkedin.com/jobs"

    _PAGE_SIZE = 10
    _MAX_PAGES = 6
    _PAUSE_SECONDS = 2.5
    _BACKOFF_SECONDS = 8.0

    def search(self, query: JobQuery) -> list[JobPosting]:
        keywords = query.keywords or "software engineer intern"
        location = query.location or "United States"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
        }
        cookie = os.environ.get("LINKEDIN_COOKIE")
        if cookie:
            headers["Cookie"] = f"li_at={cookie}"

        params: dict[str, str | int] = {"keywords": keywords, "location": location}
        if query.date_posted_days:
            params["f_TPR"] = f"r{query.date_posted_days * 86400}"

        results: list[JobPosting] = []
        seen: set[str] = set()

        with httpx.Client(timeout=30.0, follow_redirects=True, headers=headers) as client:
            for page in range(self._MAX_PAGES):
                markup = self._fetch(client, {**params, "start": page * self._PAGE_SIZE})
                if markup is None:
                    break
                cards = _CARD.findall(markup)
                if not cards:
                    break
                for card in cards:
                    posting = self._parse(card, seen)
                    if posting is None:
                        continue
                    results.append(posting)
                    if len(results) >= query.limit:
                        return results
                time.sleep(self._PAUSE_SECONDS)

        return results

    # ── internals ────────────────────────────────────────────────────────────

    def _fetch(self, client: httpx.Client, params: dict[str, str | int]) -> str | None:
        """One page, backing off twice on a throttle. None means give up."""
        for attempt in range(3):
            try:
                resp = client.get(_SEARCH_URL, params=params)
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in _THROTTLED:
                    time.sleep(self._BACKOFF_SECONDS * (attempt + 1))
                    continue
                logger.warning("linkedin_guest: {}", exc)
                return None
            except httpx.HTTPError as exc:
                logger.warning("linkedin_guest: {}", exc)
                return None
            else:
                return resp.text
        logger.info("linkedin_guest: throttled, returning what was collected")
        return None

    def _parse(self, card: str, seen: set[str]) -> JobPosting | None:
        title = _TITLE.search(card)
        link = _LINK.search(card)
        if not (title and link):
            return None
        job_id_match = _JOB_ID.search(card)
        job_id = job_id_match.group(1) if job_id_match else link.group(1)
        if job_id in seen:
            return None
        seen.add(job_id)

        employer = _EMPLOYER.search(card)
        location = _LOCATION.search(card)
        posted = _POSTED.search(card)
        return self._posting(
            native_id=job_id,
            title=_clean(title.group(1)),
            employer=_clean(employer.group(1)) if employer else "",
            location=_clean(location.group(1)) if location else "",
            posted_date=posted.group(1) if posted else "",
            apply_url=link.group(1),
        )


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value)).strip()
