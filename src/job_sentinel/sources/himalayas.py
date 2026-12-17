"""
sources/himalayas.py
─────────────────────
JobSource for Himalayas (https://himalayas.app).

Free public API — no key required.  Remote-only jobs.
Max 20 results per request.  Supports keywords, country, and seniority.

Endpoint: GET https://himalayas.app/jobs/api/search?q=&country=&seniority=
"""

from __future__ import annotations

from loguru import logger

from job_sentinel.sources.base import JobPosting, JobQuery, JobSource


class HimalayasSource(JobSource):
    """Himalayas remote-jobs API — no key, max 20 per request."""

    SOURCE_ID = "himalayas"
    LABEL = "Himalayas"
    requires_key = False
    is_scraper = False
    default_enabled = True
    homepage = "https://himalayas.app/jobs"

    _API_URL = "https://himalayas.app/jobs/api/search"

    def search(self, query: JobQuery) -> list[JobPosting]:
        params: dict[str, str | int] = {}
        if query.keywords:
            params["q"] = query.keywords
        if query.location:
            params["country"] = query.location
        if query.seniority:
            params["seniority"] = query.seniority

        try:
            with self._client() as client:
                resp = client.get(self._API_URL, params=params)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("himalayas: fetch failed — {}", exc)
            return []

        jobs_raw = data.get("jobs") or []
        results: list[JobPosting] = []

        for item in jobs_raw:
            # Build salary text from whatever fields exist
            salary_text = ""
            sal_min = item.get("minSalary")
            sal_max = item.get("maxSalary")
            if sal_min or sal_max:
                lo = f"{sal_min:,}" if sal_min else "?"
                hi = f"{sal_max:,}" if sal_max else "?"
                salary_text = f"{item.get('currency') or ''} {lo}–{hi}".strip()

            # The guid is the job's own URL. Job slugs repeat between
            # companies, so keep the company slug in the ID.
            guid = item.get("guid") or ""
            native_id = guid.partition("/companies/")[2].replace("/jobs/", ":")

            posting = self._posting(
                native_id=native_id,
                title=item.get("title", ""),
                employer=item.get("companyName", ""),
                location=", ".join(item.get("locationRestrictions") or []) or "Worldwide",
                job_type=item.get("employmentType", "") or "",
                posted_date=self._date_from_epoch(item.get("pubDate")),
                apply_url=item.get("applicationLink", "") or guid,
                description_snippet=(item.get("excerpt") or item.get("description") or "")[:350],
                salary_text=salary_text,
                is_remote=True,
            )
            results.append(posting)
            if len(results) >= query.limit:
                break

        return results
