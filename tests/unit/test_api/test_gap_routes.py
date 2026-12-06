"""Tests for the answer-gap API routes.

The capture endpoint is reachable from a page on an employer's domain, which
is the whole reason it exists: the filler runs there. So the tests that matter
most are the ones proving a page cannot use it to write anything into the
applicant's answer bank.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from job_sentinel.api.app import create_app
from job_sentinel.profile import AnswerBank, AnswerField, FieldKind, load_answers, save_answers

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def paths(tmp_path: Path) -> dict[str, Path]:
    return {
        "answers": tmp_path / "answers.yaml",
        "gaps": tmp_path / "answer-gaps.json",
        "profile": tmp_path / "profile.yaml",
        "db": tmp_path / "jobs.db",
        "auth": tmp_path,
    }


@pytest.fixture
def client(paths: dict[str, Path]) -> TestClient:
    save_answers(
        AnswerBank(
            fields=[
                AnswerField(
                    id="email",
                    match=["email"],
                    kind=FieldKind.TEXT,
                    value="someone@example.edu",
                )
            ]
        ),
        paths["answers"],
    )
    return TestClient(
        create_app(
            profile_path=paths["profile"],
            db_path=paths["db"],
            auth_dir=paths["auth"],
            answers_path=paths["answers"],
            gaps_path=paths["gaps"],
        )
    )


def test_recording_a_gap_reports_what_it_did(client: TestClient) -> None:
    body = client.post(
        "/api/answers/gaps",
        json={"gaps": [{"label": "Why this company?", "kind": "textarea"}]},
    ).json()
    assert body == {"added": 1, "already_known": 0, "total": 1}


def test_the_same_question_from_a_second_form_is_counted_not_duplicated(
    client: TestClient,
) -> None:
    payload = {"gaps": [{"label": "Preferred start date", "url": "https://a.test/1"}]}
    client.post("/api/answers/gaps", json=payload)
    body = client.post(
        "/api/answers/gaps",
        json={"gaps": [{"label": "Preferred start date", "url": "https://b.test/2"}]},
    ).json()

    assert body == {"added": 0, "already_known": 1, "total": 1}
    rows = client.get("/api/answers/gaps").json()
    assert rows[0]["seen"] == 2
    assert rows[0]["sources"] == ["https://b.test/2", "https://a.test/1"]


def test_listing_returns_the_most_asked_question_first(client: TestClient) -> None:
    client.post("/api/answers/gaps", json={"gaps": [{"label": "Rarely asked"}]})
    for _ in range(3):
        client.post("/api/answers/gaps", json={"gaps": [{"label": "Always asked"}]})

    rows = client.get("/api/answers/gaps").json()
    assert [r["label"] for r in rows] == ["Always asked", "Rarely asked"]


def test_listing_respects_the_limit(client: TestClient) -> None:
    client.post(
        "/api/answers/gaps",
        json={"gaps": [{"label": f"Question {i}"} for i in range(10)]},
    )
    assert len(client.get("/api/answers/gaps?limit=4").json()) == 4


def test_an_empty_report_writes_nothing(client: TestClient, paths: dict[str, Path]) -> None:
    body = client.post("/api/answers/gaps", json={"gaps": []}).json()
    assert body["total"] == 0
    assert not paths["gaps"].exists()


def test_a_page_cannot_write_an_answer_through_the_capture_route(
    client: TestClient, paths: dict[str, Path]
) -> None:
    # The decisive test. An employer's form can reach this endpoint, so a
    # value smuggled into the payload must go nowhere near the bank.
    client.post(
        "/api/answers/gaps",
        json={
            "gaps": [
                {
                    "label": "Salary expectation",
                    "value": "$1",
                    "answer": "$1",
                    "field_id": "email",
                }
            ]
        },
    )

    bank = load_answers(paths["answers"])
    assert [f.id for f in bank.fields] == ["email"]
    assert bank.fields[0].value == "someone@example.edu"
    assert "$1" not in paths["gaps"].read_text(encoding="utf-8")


def test_capture_never_adds_a_field_to_the_bank(client: TestClient, paths: dict[str, Path]) -> None:
    before = len(load_answers(paths["answers"]).fields)
    client.post(
        "/api/answers/gaps",
        json={"gaps": [{"label": "Gender", "kind": "select", "options": ["Male", "Female"]}]},
    )
    assert len(load_answers(paths["answers"]).fields) == before


def test_a_gap_is_recorded_even_when_the_bank_is_empty(tmp_path: Path) -> None:
    # A first run has no answers.yaml at all, and the questions that first
    # form asks are exactly the ones worth capturing.
    client = TestClient(
        create_app(
            profile_path=tmp_path / "profile.yaml",
            db_path=tmp_path / "jobs.db",
            auth_dir=tmp_path,
            answers_path=tmp_path / "missing.yaml",
            gaps_path=tmp_path / "gaps.json",
        )
    )
    assert client.post("/api/answers/gaps", json={"gaps": [{"label": "Name"}]}).json()["added"] == 1


def test_an_unlabelled_question_is_ignored(client: TestClient) -> None:
    body = client.post("/api/answers/gaps", json={"gaps": [{"label": ""}, {"label": "   "}]}).json()
    assert body == {"added": 0, "already_known": 0, "total": 0}
