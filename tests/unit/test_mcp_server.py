"""Tests for the MCP server.

The test that matters most here is negative. There is no tool that submits
an application, and there must never be one: an agent that can submit is an
agent that can send four hundred applications off a misread instruction, and
nothing about that is recoverable. A later refactor adding a convenient
``submit`` helper should fail here rather than in someone's inbox.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from job_sentinel.core.models import Application, ApplicationStage

if TYPE_CHECKING:
    from pathlib import Path

mcp_server = pytest.importorskip("job_sentinel.mcp_server", reason="the mcp extra is not installed")


@pytest.fixture
def tools() -> dict[str, object]:
    import anyio

    async def listed() -> dict[str, object]:
        found = await mcp_server.build_server().list_tools()
        return {t.name: t for t in found}

    return anyio.run(listed)


# ── the line this server holds ──────────────────────────────────────────────


def test_there_is_no_tool_that_submits_an_application(tools: dict[str, object]) -> None:
    # Not hidden behind a flag, not guarded by a confirmation. Absent.
    for name in tools:
        assert "submit" not in name, name


def test_no_tool_creates_an_account_or_handles_a_password(tools: dict[str, object]) -> None:
    for name in tools:
        for banned in ("password", "signup", "sign_up", "create_account", "verify"):
            assert banned not in name, f"{name} looks like it does {banned}"


def test_the_instructions_tell_an_agent_it_cannot_submit() -> None:
    # A model reads these before deciding what is possible, so the boundary
    # has to be stated there and not only enforced in code.
    text = mcp_server.INSTRUCTIONS.lower()
    assert "cannot submit" in text
    assert "true" in text  # the rule about only giving true answers


def test_the_answer_tool_warns_about_inventing_answers(tools: dict[str, object]) -> None:
    # This tool writes to the bank and the answer is reused on every later
    # form, so the description has to carry the warning.
    described = tools["answer_question"].description.lower()  # type: ignore[attr-defined]
    assert "true" in described
    assert "empty" in described


# ── the surface ─────────────────────────────────────────────────────────────


def test_the_loop_an_agent_needs_is_all_there(tools: dict[str, object]) -> None:
    for name in (
        "queue_postings",
        "open_postings",
        "run_status",
        "answer_question",
        "rescan_tab",
        "application_receipts",
    ):
        assert name in tools, name


def test_every_tool_says_enough_for_a_model_to_choose_it(tools: dict[str, object]) -> None:
    # A bare name is not enough to pick between eleven tools.
    for name, tool in tools.items():
        assert (tool.description or "").strip(), name  # type: ignore[attr-defined]


def test_opening_postings_takes_urls_and_a_tab_limit(tools: dict[str, object]) -> None:
    schema = tools["open_postings"].input_schema  # type: ignore[attr-defined]
    assert set(schema["properties"]) == {"urls", "limit", "tabs"}


# ── refusals ────────────────────────────────────────────────────────────────


def test_linkedin_is_refused_with_a_reason() -> None:
    import anyio

    out = json.loads(anyio.run(mcp_server.open_postings, ["https://www.linkedin.com/jobs/view/1"]))
    assert "error" in out
    assert "linkedin.com/jobs/view/1" in out["urls"][0]
    # The reason matters: an agent told only "no" will try something else.
    assert "employer" in out["why"].lower()


def test_an_employer_board_is_not_refused_out_of_hand() -> None:
    # It may still fail to open, but not because of the host.
    from job_sentinel.core.runner import is_refused

    assert is_refused("https://job-boards.greenhouse.io/acme/jobs/1") is False


# ── reading state without a browser ─────────────────────────────────────────


def test_looking_up_a_label_with_no_answer_says_so() -> None:
    out = json.loads(mcp_server.lookup_answer("a question nobody has ever asked on a form"))
    assert out["answer"] is None
    assert "nothing in the bank" in out["why"]


def test_the_unanswered_list_is_json_an_agent_can_read() -> None:
    assert isinstance(json.loads(mcp_server.unanswered_questions(limit=1)), list)


def test_receipts_come_back_with_totals() -> None:
    out = json.loads(mcp_server.application_receipts(limit=1))
    assert "totals" in out
    assert "worst_fields" in out


# ── driving the run through a stand-in runner ───────────────────────────────


class FakeRunner:
    """Records what the tools ask of the runner, and can be told to refuse."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.fail_with: Exception | None = None

    def _hit(self, name: str, payload: object) -> dict[str, object]:
        self.calls.append((name, payload))
        if self.fail_with is not None:
            raise self.fail_with
        return {"ok": name}

    async def start(self, postings: list[dict[str, str]], concurrency: int) -> dict[str, object]:
        return self._hit("start", (postings, concurrency))

    async def answer(self, label: str, value: str, kind: str, note: str) -> dict[str, object]:
        return self._hit("answer", (label, value, kind, note))

    async def rescan(self, tab: str) -> dict[str, object]:
        return self._hit("rescan", tab)

    async def skip(self, tab: str) -> dict[str, object]:
        return self._hit("skip", tab)

    async def stop(self) -> dict[str, object]:
        return self._hit("stop", None)

    def status(self) -> dict[str, object]:
        return self._hit("status", None)


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner()
    monkeypatch.setattr(mcp_server, "_runner", lambda: fake)
    return fake


def test_opening_urls_starts_one_tab_each_with_the_asked_concurrency(runner: FakeRunner) -> None:
    import anyio

    urls = ["https://job-boards.greenhouse.io/acme/jobs/1", "https://jobs.lever.co/acme/2"]
    out = json.loads(anyio.run(lambda: mcp_server.open_postings(urls, tabs=2)))

    assert out == {"ok": "start"}
    (_, (postings, concurrency)) = runner.calls[0]
    assert [p["url"] for p in postings] == urls
    assert concurrency == 2


def test_one_refused_url_stops_the_whole_batch(runner: FakeRunner) -> None:
    import anyio

    urls = ["https://jobs.lever.co/acme/2", "https://www.linkedin.com/jobs/view/1"]
    out = json.loads(anyio.run(mcp_server.open_postings, urls))

    assert out["urls"] == ["https://www.linkedin.com/jobs/view/1"]
    assert runner.calls == []


def test_a_runner_that_cannot_start_comes_back_as_an_error(runner: FakeRunner) -> None:
    import anyio

    runner.fail_with = RuntimeError("a run is already open")
    out = json.loads(anyio.run(mcp_server.open_postings, ["https://jobs.lever.co/acme/2"]))

    assert out == {"error": "a run is already open"}


def test_an_empty_queue_is_reported_rather_than_started(
    runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    import anyio

    monkeypatch.setattr(mcp_server, "queue_postings", lambda limit=25: json.dumps({"postings": []}))
    out = json.loads(anyio.run(mcp_server.open_postings))

    assert out == {"error": "nothing is queued"}
    assert runner.calls == []


def test_the_queue_feeds_a_run_when_no_urls_are_given(
    runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    import anyio

    queued = [{"url": "https://jobs.lever.co/acme/2", "title": "SWE Intern", "company": "Acme"}]
    seen: list[int] = []

    def fake_queue(limit: int = 25) -> str:
        seen.append(limit)
        return json.dumps({"postings": queued})

    monkeypatch.setattr(mcp_server, "queue_postings", fake_queue)
    anyio.run(lambda: mcp_server.open_postings(limit=3, tabs=1))

    assert seen == [3]
    assert runner.calls[0][1] == (queued, 1)


def test_an_answer_is_passed_through_with_its_kind_and_note(runner: FakeRunner) -> None:
    import anyio

    out = json.loads(
        anyio.run(
            lambda: mcp_server.answer_question(
                "Preferred office", "", kind="text", note="depends on the posting"
            )
        )
    )

    assert out == {"ok": "answer"}
    assert runner.calls == [("answer", ("Preferred office", "", "text", "depends on the posting"))]


def test_answering_with_no_run_open_is_an_error_not_a_crash(runner: FakeRunner) -> None:
    import anyio

    runner.fail_with = RuntimeError("no run is open")
    out = json.loads(anyio.run(lambda: mcp_server.answer_question("Anything", "x")))

    assert out == {"error": "no run is open"}


@pytest.mark.parametrize("tool", ["rescan_tab", "skip_tab"])
def test_an_unknown_tab_is_an_error_not_a_crash(runner: FakeRunner, tool: str) -> None:
    import anyio

    runner.fail_with = LookupError("no such tab")
    out = json.loads(anyio.run(getattr(mcp_server, tool), "t9"))

    assert out == {"error": "no such tab"}


def test_status_and_stop_read_straight_from_the_runner(runner: FakeRunner) -> None:
    import anyio

    assert json.loads(mcp_server.run_status()) == {"ok": "status"}
    assert json.loads(anyio.run(mcp_server.stop_run)) == {"ok": "stop"}


def test_resume_for_reports_the_route_and_why() -> None:
    out = json.loads(mcp_server.resume_for("Machine Learning Intern", "pytorch models"))

    # CI has no personal profile, so the file may legitimately be empty.
    assert set(out) == {"file", "reason", "matched", "confident"}


# ── the queue the agent works from ──────────────────────────────────────────


def _seed_queue(db_path: object, rows: list[tuple[str, str, ApplicationStage]]) -> None:
    from job_sentinel.db.repository import JobRepository

    repo = JobRepository(db_path)  # type: ignore[arg-type]
    try:
        for title, url, stage in rows:
            repo.create_application(Application(title=title, employer="Acme", url=url, stage=stage))
    finally:
        repo.close()


@pytest.fixture
def queue_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from types import SimpleNamespace

    from job_sentinel.config import settings as settings_module

    db_path = tmp_path / "queue.db"
    monkeypatch.setattr(settings_module, "get_settings", lambda: SimpleNamespace(db_path=db_path))
    return db_path


def test_the_queue_leaves_out_linkedin_and_anything_not_saved(queue_db: Path) -> None:
    _seed_queue(
        queue_db,
        [
            ("Backend Intern", "https://boards.greenhouse.io/acme/jobs/1", ApplicationStage.SAVED),
            ("Data Intern", "https://www.linkedin.com/jobs/view/2", ApplicationStage.SAVED),
            (
                "Applied Intern",
                "https://boards.greenhouse.io/acme/jobs/3",
                ApplicationStage.APPLIED,
            ),
        ],
    )

    out = json.loads(mcp_server.queue_postings())

    assert [p["title"] for p in out["postings"]] == ["Backend Intern"]
    assert out["count"] == 1


def test_the_queue_puts_employer_boards_ahead_of_listing_sites(queue_db: Path) -> None:
    # The listing site is the newest row, so it would lead if nothing sorted it.
    _seed_queue(
        queue_db,
        [
            ("Employer Role", "https://jobs.lever.co/acme/1", ApplicationStage.SAVED),
            ("Listing Role", "https://www.indeed.com/viewjob?jk=1", ApplicationStage.SAVED),
        ],
    )

    out = json.loads(mcp_server.queue_postings())

    assert [p["title"] for p in out["postings"]] == ["Employer Role", "Listing Role"]


def test_the_queue_honours_the_limit(queue_db: Path) -> None:
    _seed_queue(
        queue_db,
        [
            (f"Role {i}", f"https://jobs.lever.co/acme/{i}", ApplicationStage.SAVED)
            for i in range(5)
        ],
    )

    out = json.loads(mcp_server.queue_postings(limit=2))

    assert out["count"] == 2
    assert len(out["postings"]) == 2
