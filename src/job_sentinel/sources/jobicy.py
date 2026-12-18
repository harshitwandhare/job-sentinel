"""
sources/jobicy.py
─────────────────
JobSource for Jobicy (https://jobicy.com) — remote jobs, free JSON API, no key.

Supports a geo filter, so a US-only search does not come back full of roles
the applicant cannot legally take.

Endpoint: GET https://jobicy.com/api/v2/remote-jobs
"""

from __future__ import annotations

import html
from typing import Any

from loguru import logger

from job_sentinel.sources.base import JobPosting, JobQuery, JobSource, keywords_match

#: Jobicy's own industry slugs, not free text.
DEFAULT_INDUSTRIES: tuple[str, ...] = ("engineering", "data-science")


class JobicySource(JobSource):
    """Jobicy remote job board — no key needed."""

    SOURCE_ID = "jobicy"
    LABEL = "Jobicy"
    requires_key = False
    is_scraper = False
    default_enabled = True
    homepage = "https://jobicy.com"

    _API_URL = "https://jobicy.com/api/v2/remote-jobs"
    _PER_INDUSTRY = 50

    def search(self, query: JobQuery) -> list[JobPosting]:
        keywords = query.keywords.lower()
        results: list[JobPosting] = []
        seen: set[str] = set()

        with self._client() as client:
            for industry in DEFAULT_INDUSTRIES:
                params: dict[str, str | int] = {
                    "count": self._PER_INDUSTRY,
                    "industry": industry,
                }
                # Jobicy wants a geo slug; anything else is silently ignored.
                if "united states" in query.location.lower() or query.location.upper() == "US":
                    params["geo"] = "usa"

                try:
                    resp = client.get(self._API_URL, params=params)
                    resp.raise_for_status()
                    payload = resp.json()
                except Exception as exc:
                    logger.warning("jobicy: {} failed — {}", industry, exc)
                    continue

                for item in payload.get("jobs") or []:
                    posting = self._to_posting(item, seen)
                    if posting is None:
                        continue
                    if not keywords_match(self._haystack(item), keywords):
                        continue
                    results.append(posting)
                    if len(results) >= query.limit:
                        return results

        return results

    # ── internals ────────────────────────────────────────────────────────────

    @staticmethod
    def _haystack(item: dict[str, Any]) -> str:
        level = item.get("jobLevel")
        text = " ".join(
            [
                str(item.get("jobTitle", "")),
                str(item.get("companyName", "")),
                str(item.get("jobExcerpt", "")),
                " ".join(str(x) for x in level) if isinstance(level, list) else str(level or ""),
            ]
        )
        return html.unescape(text).lower()

    def _to_posting(self, item: dict[str, Any], seen: set[str]) -> JobPosting | None:
        job_id = str(item.get("id", ""))
        if not job_id or job_id in seen:
            return None
        seen.add(job_id)
        industry = item.get("jobIndustry")
        return self._posting(
            native_id=job_id,
            title=html.unescape(str(item.get("jobTitle", ""))),
            employer=html.unescape(str(item.get("companyName", ""))),
            location=html.unescape(str(item.get("jobGeo", ""))),
            job_type=", ".join(str(t) for t in item.get("jobType") or []),
            posted_date=str(item.get("pubDate", "")),
            apply_url=str(item.get("url", "")),
            description_snippet=str(item.get("jobExcerpt", "")),
            salary_text=str(item.get("annualSalaryMin", "") or ""),
            is_remote=True,
            tags=[str(x) for x in industry] if isinstance(industry, list) else [],
        )
