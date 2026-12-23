"""Tests for the /api/apply/run routes.

The runner opens real browser tabs, so these swap it for a recording fake and
check what the routes hand it: which tracker rows become postings, in what
order, and how the runner's errors map to HTTP status codes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from job_sentinel.api.app import create_app
from job_sentinel.core.models import Application, ApplicationStage
from job_sentinel.db.repository import JobRepository

if TYPE_CHECKING:
    from pathlib import Path


class FakeRunner:
    """Records calls and raises what the test asks for."""

    def __init__(self) -> None:
        self.started: list[tuple[list[dict[str, str]], int]] = []
        self.raises: Exception | None = None

    def _maybe_raise(self) -> None:
        if self.raises is not None:
            raise self.raises

    async def start(self, postings: list[dict[str, str]], concurrency: int) -> dict[str, Any]:
        self._maybe_raise()
        self.started.append((postings, concurrency))
        return {"opened": len(postings)}

    async def answer(self, label: str, value: str, **kw: Any) -> dict[str, Any]:
        self._maybe_raise()
        return {"label": label, "value": value, **kw}

    async def rescan(self, tab: str) -> dict[str, Any]:
        self._maybe_raise()
        return {"rescanned": tab}

    async def reopen(self, tab: str) -> dict[str, Any]:
        self._maybe_raise()
        return {"reopened": tab}

    async def skip(self, tab: str) -> dict[str, Any]:
        self._maybe_raise()
        return {"skipped": tab}

    async def screenshot(self, tab: str) -> bytes:
        self._maybe_raise()
        return b"\x89PNG-bytes"


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner()
    monkeypatch.setattr("job_sentinel.core.runner.get_runner", lambda **_: fake)
    return fake


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "jobs.db"
    monkeypatch.setattr(
        "job_sentinel.config.settings.get_settings", lambda: SimpleNamespace(db_path=path)
    )
    return path


@pytest.fixture
def client(tmp_path: Path, db_path: Path, runner: FakeRunner) -> TestClient:
    return TestClient(
        create_app(
            profile_path=tmp_path / "profile.yaml",
            db_path=db_path,
            auth_dir=tmp_path,
            answers_path=tmp_path / "answers.yaml",
            gaps_path=tmp_path / "gaps.json",
            receipts_path=tmp_path / "receipts.json",
        )
    )


def save(db_path: Path, url: str, stage: ApplicationStage = ApplicationStage.SAVED) -> None:
    repo = JobRepository(db_path)
    try:
        repo.create_application(
            Application(title=f"Intern {url[-3:]}", employer="Acme", url=url, stage=stage)
        )
    finally:
        repo.close()


def test_start_with_an_empty_tracker_is_a_conflict(client: TestClient) -> None:
    res = client.post("/api/apply/run/start", json={})
    assert res.status_code == 409
    assert "nothing is queued" in res.json()["detail"]


def test_start_queues_saved_rows_and_drops_linkedin(
    client: TestClient, db_path: Path, runner: FakeRunner
) -> None:
    save(db_path, "https://boards.greenhouse.io/acme/jobs/111")
    save(db_path, "https://www.linkedin.com/jobs/view/222")
    save(db_path, "https://jobs.lever.co/acme/333", ApplicationStage.APPLIED)

    res = client.post("/api/apply/run/start", json={"concurrency": 3})

    assert res.status_code == 200
    postings, concurrency = runner.started[0]
    assert [p["url"] for p in postings] == ["https://boards.greenhouse.io/acme/jobs/111"]
    assert postings[0]["company"] == "Acme"
    assert concurrency == 3


def test_start_puts_listing_sites_behind_direct_boards(
    client: TestClient, db_path: Path, runner: FakeRunner
) -> None:
    save(db_path, "https://www.indeed.com/viewjob?jk=aaa")
    save(db_path, "https://jobs.lever.co/acme/bbb")

    client.post("/api/apply/run/start", json={})

    urls = [p["url"] for p in runner.started[0][0]]
    assert urls == ["https://jobs.lever.co/acme/bbb", "https://www.indeed.com/viewjob?jk=aaa"]


def test_start_with_named_postings_ignores_the_tracker(
    client: TestClient, db_path: Path, runner: FakeRunner
) -> None:
    save(db_path, "https://jobs.lever.co/acme/tracked")
    named = {"url": "https://jobs.ashbyhq.com/acme/one", "title": "One", "company": "Acme"}

    client.post("/api/apply/run/start", json={"postings": [named]})

    assert [p["url"] for p in runner.started[0][0]] == [named["url"]]


def test_start_maps_a_runner_failure_to_503(client: TestClient, runner: FakeRunner) -> None:
    runner.raises = RuntimeError("browser not installed")
    res = client.post(
        "/api/apply/run/start",
        json={"postings": [{"url": "https://jobs.lever.co/acme/x", "title": "", "company": ""}]},
    )
    assert res.status_code == 503
    assert res.json()["detail"] == "browser not installed"


def test_answer_passes_the_remember_flag_through(client: TestClient) -> None:
    res = client.post(
        "/api/apply/run/answer",
        json={"label": "Pronouns", "value": "they/them", "remember": False},
    )
    assert res.status_code == 200
    assert res.json()["remember"] is False


def test_answer_with_no_run_open_is_a_conflict(client: TestClient, runner: FakeRunner) -> None:
    runner.raises = RuntimeError("no run is open")
    res = client.post("/api/apply/run/answer", json={"label": "Q", "value": "A"})
    assert res.status_code == 409


@pytest.mark.parametrize("action", ["rescan", "reopen", "skip"])
def test_tab_actions_return_the_runner_result(client: TestClient, action: str) -> None:
    res = client.post(f"/api/apply/run/{action}", params={"tab": "t1"})
    assert res.status_code == 200
    assert "t1" in res.json().values()


@pytest.mark.parametrize("action", ["rescan", "reopen", "skip"])
def test_tab_actions_on_an_unknown_tab_are_404(
    client: TestClient, runner: FakeRunner, action: str
) -> None:
    runner.raises = LookupError("no such tab")
    res = client.post(f"/api/apply/run/{action}", params={"tab": "gone"})
    assert res.status_code == 404
    assert res.json()["detail"] == "no such tab"


def test_shot_returns_a_png(client: TestClient) -> None:
    res = client.get("/api/apply/run/shot", params={"tab": "t1"})
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/png"
    assert res.content == b"\x89PNG-bytes"


def test_shot_of_an_unknown_tab_is_404(client: TestClient, runner: FakeRunner) -> None:
    runner.raises = LookupError("no such tab")
    assert client.get("/api/apply/run/shot", params={"tab": "gone"}).status_code == 404
