"""Tests for `apply import`.

Importing an outside screening run is the one path into the tracker that did
not screen the postings itself, so the tests concentrate on it not undoing
what a screen already decided: a blocked posting stays out, and a posting
already tracked in any stage does not come back as a fresh lead.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from job_sentinel.__main__ import app
from job_sentinel.core.models import Application, ApplicationStage
from job_sentinel.db.repository import JobRepository

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI at a throwaway database."""
    target = tmp_path / "jobs.db"
    monkeypatch.setenv("DB_PATH", str(target))
    from job_sentinel.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    yield target
    settings_module.get_settings.cache_clear()


def write(path: Path, rows: list[dict[str, object]]) -> Path:
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def postings(tmp_path: Path, rows: list[dict[str, object]]) -> Path:
    return write(tmp_path / "scan.json", rows)


def tracked(db_path: Path) -> list[Application]:
    repo = JobRepository(db_path)
    try:
        return repo.list_applications(limit=1000)
    finally:
        repo.close()


def test_imports_a_screened_posting(db: Path, tmp_path: Path) -> None:
    src = postings(
        tmp_path,
        [
            {
                "url": "https://boards.greenhouse.io/acme/jobs/1",
                "company": "Acme",
                "title": "Software Engineer Intern",
                "location": "Dallas, TX",
                "verdict": "OPEN",
            }
        ],
    )
    result = runner.invoke(app, ["apply", "import", str(src)])

    assert result.exit_code == 0
    assert "1 queued" in result.stdout
    rows = tracked(db)
    assert len(rows) == 1
    assert rows[0].employer == "Acme"
    assert rows[0].stage is ApplicationStage.SAVED
    assert "screened OPEN" in rows[0].notes


def test_a_blocked_posting_is_left_out(db: Path, tmp_path: Path) -> None:
    # The screen already read this posting's own text and ruled the applicant
    # out. Putting it in front of the filler is the opposite of screening.
    src = postings(
        tmp_path,
        [
            {"url": "https://a.test/1", "verdict": "BLOCK"},
            {"url": "https://a.test/2", "verdict": "OPEN"},
        ],
    )
    result = runner.invoke(app, ["apply", "import", str(src)])

    assert "1 queued" in result.stdout
    assert "1 blocked by the screen" in result.stdout
    assert [a.url for a in tracked(db)] == ["https://a.test/2"]


def test_blocked_postings_can_be_imported_on_purpose(db: Path, tmp_path: Path) -> None:
    src = postings(tmp_path, [{"url": "https://a.test/1", "verdict": "BLOCK"}])
    runner.invoke(app, ["apply", "import", str(src), "--blocked"])
    assert len(tracked(db)) == 1


def test_a_posting_already_tracked_is_not_queued_again(db: Path, tmp_path: Path) -> None:
    repo = JobRepository(db)
    repo.create_application(
        Application(url="https://a.test/1", title="Old", stage=ApplicationStage.REJECTED)
    )
    repo.close()

    src = postings(tmp_path, [{"url": "https://a.test/1", "verdict": "OPEN"}])
    result = runner.invoke(app, ["apply", "import", str(src)])

    assert "0 queued" in result.stdout
    assert "1 already tracked" in result.stdout
    # A rejection must not come back next week as a fresh lead.
    assert [a.stage for a in tracked(db)] == [ApplicationStage.REJECTED]


def test_duplicate_urls_inside_one_file_are_collapsed(db: Path, tmp_path: Path) -> None:
    src = postings(
        tmp_path,
        [
            {"url": "https://a.test/1", "verdict": "OPEN"},
            {"url": "https://A.TEST/1", "verdict": "OPEN"},
        ],
    )
    runner.invoke(app, ["apply", "import", str(src)])
    assert len(tracked(db)) == 1


def test_rows_without_a_url_are_ignored(db: Path, tmp_path: Path) -> None:
    src = postings(tmp_path, [{"title": "No link"}, {"url": ""}, "a string", 7])
    result = runner.invoke(app, ["apply", "import", str(src)])
    assert result.exit_code == 0
    assert tracked(db) == []


def test_limit_stops_early(db: Path, tmp_path: Path) -> None:
    src = postings(tmp_path, [{"url": f"https://a.test/{i}"} for i in range(10)])
    runner.invoke(app, ["apply", "import", str(src), "--limit", "3"])
    assert len(tracked(db)) == 3


def test_a_missing_file_fails_clearly(db: Path, tmp_path: Path) -> None:
    result = runner.invoke(app, ["apply", "import", str(tmp_path / "nope.json")])
    assert result.exit_code == 1
    assert "No such file" in result.stdout


def test_a_corrupt_file_fails_clearly(db: Path, tmp_path: Path) -> None:
    src = tmp_path / "bad.json"
    src.write_text("{ not json", encoding="utf-8")
    result = runner.invoke(app, ["apply", "import", str(src)])
    assert result.exit_code == 1
    assert "Could not read" in result.stdout


def test_a_json_object_is_rejected_rather_than_half_imported(db: Path, tmp_path: Path) -> None:
    src = tmp_path / "obj.json"
    src.write_text(json.dumps({"url": "https://a.test/1"}), encoding="utf-8")
    result = runner.invoke(app, ["apply", "import", str(src)])
    assert result.exit_code == 1
    assert "array" in result.stdout
    assert tracked(db) == []


def test_employer_is_read_from_either_spelling(db: Path, tmp_path: Path) -> None:
    src = postings(
        tmp_path,
        [
            {"url": "https://a.test/1", "employer": "From employer"},
            {"url": "https://a.test/2", "company": "From company"},
        ],
    )
    runner.invoke(app, ["apply", "import", str(src)])
    assert {a.employer for a in tracked(db)} == {"From employer", "From company"}
