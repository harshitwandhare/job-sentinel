"""Tests for the MCP server.

The test that matters most here is negative. There is no tool that submits
an application, and there must never be one: an agent that can submit is an
agent that can send four hundred applications off a misread instruction, and
nothing about that is recoverable. A later refactor adding a convenient
``submit`` helper should fail here rather than in someone's inbox.
"""

from __future__ import annotations

import json

import pytest

mcp_server = pytest.importorskip(
    "job_sentinel.mcp_server", reason="the mcp extra is not installed"
)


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
