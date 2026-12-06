"""Tests for serving the routed resume as bytes.

The filler needs the file, not a path: a page cannot read the disk. That makes
this the one route that turns a line of hand-edited YAML into a file download,
so the test that matters most is the one proving a routing rule cannot reach
outside the resume library.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from job_sentinel.api.app import create_app
from job_sentinel.profile import AnswerBank, save_answers

if TYPE_CHECKING:
    from pathlib import Path

AI = "ai-ml.pdf"
SWE = "swe.pdf"


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """A resume library with two real files in it."""
    root = tmp_path / "resumes"
    root.mkdir()
    (root / AI).write_bytes(b"%PDF-1.7 ai\n")
    (root / SWE).write_bytes(b"%PDF-1.7 swe\n")
    return root


def build(tmp_path: Path, bank: AnswerBank) -> TestClient:
    answers = tmp_path / "answers.yaml"
    save_answers(bank, answers)
    return TestClient(
        create_app(
            profile_path=tmp_path / "profile.yaml",
            db_path=tmp_path / "jobs.db",
            auth_dir=tmp_path,
            answers_path=answers,
        )
    )


@pytest.fixture
def client(tmp_path: Path, library: Path) -> TestClient:
    return build(
        tmp_path,
        AnswerBank(
            resume_root=str(library),
            resume_default=SWE,
            resume_routing=[
                {"match": ["machine learning", "deep learning"], "file": AI},
                {"match": ["software engineer", "backend"], "file": SWE},
            ],
        ),
    )


# ── the ordinary case ───────────────────────────────────────────────────────


def test_the_routed_file_comes_back_as_a_pdf(client: TestClient) -> None:
    resp = client.get("/api/answers/resume/file", params={"title": "Machine Learning Intern"})
    assert resp.status_code == 200
    assert resp.content == b"%PDF-1.7 ai\n"
    assert resp.headers["content-type"] == "application/pdf"


def test_the_headers_name_the_variant_and_why(client: TestClient) -> None:
    # The overlay shows these without a second request, so a wrong resume is
    # visible before the application goes out rather than after.
    resp = client.get("/api/answers/resume/file", params={"title": "Backend Engineer Intern"})
    assert resp.headers["x-resume-variant"] == SWE
    assert "backend" in resp.headers["x-resume-reason"]
    assert resp.headers["x-resume-confident"] == "1"


def test_a_fallback_is_served_but_flagged_as_unsure(client: TestClient) -> None:
    resp = client.get("/api/answers/resume/file", params={"title": "Quantitative Trader"})
    assert resp.status_code == 200
    assert resp.headers["x-resume-variant"] == SWE
    assert resp.headers["x-resume-confident"] == "0"


def test_the_description_is_read_when_the_title_says_nothing(client: TestClient) -> None:
    resp = client.get(
        "/api/answers/resume/file",
        params={"title": "Technical Intern", "description": "You will train deep learning models"},
    )
    assert resp.headers["x-resume-variant"] == AI


def test_the_variant_headers_are_readable_by_the_extension(client: TestClient) -> None:
    # A cross-origin fetch sees no custom header unless it is exposed, and the
    # worker reads the variant off the response.
    resp = client.get("/api/answers/resume/file", params={"title": "Backend Engineer"})
    exposed = resp.headers["access-control-expose-headers"]
    assert "X-Resume-Variant" in exposed
    assert "X-Resume-Reason" in exposed


# ── the line this route has to hold ─────────────────────────────────────────


def test_a_routing_rule_cannot_escape_the_resume_library(tmp_path: Path, library: Path) -> None:
    # answers.yaml is hand-edited, and a file field is a path. Serving
    # whatever it points at would turn one careless line into a file read.
    secret = tmp_path / "id_rsa"
    secret.write_bytes(b"PRIVATE KEY")
    client = build(
        tmp_path,
        AnswerBank(
            resume_root=str(library),
            resume_routing=[{"match": ["engineer"], "file": "../id_rsa"}],
        ),
    )
    resp = client.get("/api/answers/resume/file", params={"title": "Engineer"})
    assert resp.status_code == 400
    assert b"PRIVATE KEY" not in resp.content


def test_an_absolute_path_in_a_rule_is_refused_too(tmp_path: Path, library: Path) -> None:
    secret = tmp_path / "id_rsa"
    secret.write_bytes(b"PRIVATE KEY")
    client = build(
        tmp_path,
        AnswerBank(
            resume_root=str(library),
            resume_routing=[{"match": ["engineer"], "file": str(secret)}],
        ),
    )
    assert client.get("/api/answers/resume/file", params={"title": "Engineer"}).status_code == 400


# ── the ways it can have nothing to serve ───────────────────────────────────


def test_a_missing_file_says_which_one(tmp_path: Path, library: Path) -> None:
    client = build(
        tmp_path,
        AnswerBank(
            resume_root=str(library),
            resume_routing=[{"match": ["engineer"], "file": "not-built-yet.pdf"}],
        ),
    )
    resp = client.get("/api/answers/resume/file", params={"title": "Engineer"})
    assert resp.status_code == 404
    assert "not-built-yet.pdf" in resp.json()["detail"]


def test_no_resume_root_is_a_configuration_problem_not_a_missing_file(tmp_path: Path) -> None:
    # 409 rather than 404 on purpose: the filler should say "set resume_root",
    # not "your resume is missing".
    client = build(
        tmp_path,
        AnswerBank(resume_routing=[{"match": ["engineer"], "file": SWE}]),
    )
    resp = client.get("/api/answers/resume/file", params={"title": "Engineer"})
    assert resp.status_code == 409
    assert "resume_root" in resp.json()["detail"]


def test_nothing_routed_and_no_default_is_a_404(tmp_path: Path, library: Path) -> None:
    client = build(tmp_path, AnswerBank(resume_root=str(library)))
    assert client.get("/api/answers/resume/file", params={"title": "Engineer"}).status_code == 404
