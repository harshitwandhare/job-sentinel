"""Tests for the receipt API routes.

The POST endpoint is reachable from a page on an employer's domain, because
that is where the filler runs. So the tests that matter are the ones proving a
page cannot use it to claim an application was submitted, or to write anything
that changes a later run.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from job_sentinel.api.app import create_app

if TYPE_CHECKING:
    from pathlib import Path

URL = "https://jobs.lever.co/acme/1"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return TestClient(
        create_app(
            profile_path=tmp_path / "profile.yaml",
            db_path=tmp_path / "jobs.db",
            auth_dir=tmp_path,
            answers_path=tmp_path / "answers.yaml",
            gaps_path=tmp_path / "gaps.json",
            receipts_path=tmp_path / "receipts.json",
        )
    )


def body(**kw: object) -> dict[str, object]:
    return {"url": URL, "title": "Backend Intern", "ats": "lever", **kw}


# ── recording ───────────────────────────────────────────────────────────────


def test_posting_a_pass_reports_what_was_recorded(client: TestClient) -> None:
    out = client.post(
        "/api/apply/receipt",
        json=body(
            resume="swe.pdf",
            fields=[
                {"label": "Email", "outcome": "filled", "value": "a@b.test"},
                {"label": "GPA", "outcome": "needs_you", "reason": "you answer this one"},
            ],
        ),
    ).json()
    assert out["counts"] == {"filled": 1, "needs_you": 1, "not_filled": 0}
    assert out["needs_attention"] is True
    assert out["total"] == 1


def test_a_clean_pass_with_a_resume_needs_no_attention(client: TestClient) -> None:
    out = client.post(
        "/api/apply/receipt",
        json=body(resume="swe.pdf", fields=[{"label": "Email", "outcome": "filled", "value": "a"}]),
    ).json()
    assert out["needs_attention"] is False


def test_a_pass_with_no_resume_is_flagged(client: TestClient) -> None:
    # Every field filled and no resume attached still needs a human.
    out = client.post(
        "/api/apply/receipt",
        json=body(fields=[{"label": "Email", "outcome": "filled", "value": "a"}]),
    ).json()
    assert out["needs_attention"] is True


def test_a_pass_without_a_url_is_refused(client: TestClient) -> None:
    assert client.post("/api/apply/receipt", json={"title": "no url"}).status_code == 422


def test_the_receipt_survives_a_restart(client: TestClient, tmp_path: Path) -> None:
    client.post("/api/apply/receipt", json=body(resume="swe.pdf"))
    assert (tmp_path / "receipts.json").is_file()
    assert client.get("/api/apply/receipts").json()["totals"]["passes"] == 1


# ── what a page cannot do through this route ────────────────────────────────


def test_a_page_cannot_mark_an_application_submitted(client: TestClient) -> None:
    # `submitted` is not on the request model at all, so this is silently
    # dropped rather than honoured. The applicant alone marks a submission.
    client.post("/api/apply/receipt", json=body(submitted=True))
    row = client.get("/api/apply/receipts").json()["receipts"][0]
    assert row["submitted"] is False


def test_a_page_cannot_claim_a_field_filled_without_a_value(client: TestClient) -> None:
    client.post(
        "/api/apply/receipt",
        json=body(fields=[{"label": "Start date", "outcome": "not_filled", "value": "soon"}]),
    )
    row = client.get("/api/apply/receipts").json()["receipts"][0]
    assert row["fields"][0]["value"] == ""


def test_a_private_value_is_redacted_on_the_way_in(client: TestClient) -> None:
    client.post(
        "/api/apply/receipt",
        json=body(fields=[{"label": "GPA", "outcome": "filled", "value": "3.9", "private": True}]),
    )
    rows = client.get("/api/apply/receipts").text
    assert "3.9" not in rows


# ── reading them back ───────────────────────────────────────────────────────


def test_the_listing_carries_totals_and_the_worst_fields(client: TestClient) -> None:
    refused = {"label": "Desired salary", "outcome": "not_filled"}
    for i in range(3):
        client.post(
            "/api/apply/receipt",
            json=body(url=f"https://jobs.lever.co/acme/{i}", resume="swe.pdf", fields=[refused]),
        )
    out = client.get("/api/apply/receipts").json()
    assert out["totals"]["passes"] == 3
    assert out["totals"]["not_filled"] == 3
    assert out["worst_fields"][0] == {"label": "Desired salary", "failed": 3}


def test_failures_only_hides_the_clean_passes(client: TestClient) -> None:
    client.post("/api/apply/receipt", json=body(url="https://a.test/1", resume="swe.pdf"))
    client.post(
        "/api/apply/receipt",
        json=body(
            url="https://b.test/2",
            resume="swe.pdf",
            fields=[{"label": "X", "outcome": "not_filled"}],
        ),
    )
    rows = client.get("/api/apply/receipts", params={"failures_only": True}).json()["receipts"]
    assert [r["url"] for r in rows] == ["https://b.test/2"]


def test_the_limit_is_honoured(client: TestClient) -> None:
    for i in range(5):
        client.post("/api/apply/receipt", json=body(url=f"https://x.test/{i}"))
    out = client.get("/api/apply/receipts", params={"limit": 2}).json()
    assert len(out["receipts"]) == 2
    assert out["totals"]["passes"] == 5  # totals still cover everything


def test_an_empty_log_answers_rather_than_erroring(client: TestClient) -> None:
    out = client.get("/api/apply/receipts").json()
    assert out["receipts"] == []
    assert out["totals"]["passes"] == 0


# ── marking a submission ────────────────────────────────────────────────────


def test_the_applicant_can_mark_one_submitted(client: TestClient) -> None:
    client.post("/api/apply/receipt", json=body(resume="swe.pdf"))
    assert client.post("/api/apply/receipt/submitted", params={"url": URL}).status_code == 200
    row = client.get("/api/apply/receipts").json()["receipts"][0]
    assert row["submitted"] is True


def test_marking_an_unknown_posting_is_a_404(client: TestClient) -> None:
    resp = client.post("/api/apply/receipt/submitted", params={"url": "https://nowhere.test"})
    assert resp.status_code == 404
