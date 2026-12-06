"""Tests for the headed apply runner's own logic.

No browser is started here. What is worth testing without one is the part
that decides things: how many tabs may open, what a tab reports, which
questions surface as needing an answer, and whether a value the form kept
counts as filled. The browser work itself was verified against live
Greenhouse, Lever, Ashby and Workday pages.

The rule most of these exist to hold is that nothing reports a fill it did
not make. A truncated city or a half-typed answer that reads as done is worse
than an empty box, because the application goes out looking complete.
"""

from __future__ import annotations

import pytest

from job_sentinel.core.runner import (
    DEFAULT_CONCURRENCY,
    MAX_CONCURRENCY,
    ApplyRunner,
    Question,
    Tab,
    TabState,
    _fits_a_choice,
    _same_value,
    clamp_concurrency,
    get_runner,
    is_aggregator,
    is_refused,
)


@pytest.fixture
def runner(tmp_path) -> ApplyRunner:
    return ApplyRunner(
        answers_path=tmp_path / "answers.yaml",
        gaps_path=tmp_path / "gaps.json",
        receipts_path=tmp_path / "receipts.json",
        profile_dir=tmp_path / "profile",
    )


def tab(**kw) -> Tab:
    base = {"id": "a1", "url": "https://jobs.example.test/1", "title": "Backend Intern"}
    return Tab(**{**base, **kw})


# ── did the control keep what we asked for ──────────────────────────────────


def test_a_reformatted_value_counts_as_kept() -> None:
    # A phone field rewrites punctuation. The answer is still in the form.
    assert _same_value("+1 945-396-5740", "+1 (945) 396-5740") is True


def test_a_truncated_value_does_not_count() -> None:
    # This is the case that matters. Typing only part of a city left
    # "Richardson, Texas, U" in a box that then read as filled.
    assert _same_value("Richardson, Texas, U", "Richardson, Texas, United States") is False


def test_an_empty_control_never_counts() -> None:
    assert _same_value("", "Richardson") is False
    assert _same_value("   ", "Richardson") is False


def test_a_different_value_does_not_count() -> None:
    assert _same_value("Dallas", "Richardson") is False


def test_case_and_spacing_are_ignored() -> None:
    assert _same_value("united states", "United States") is True


# ── what a tab reports ──────────────────────────────────────────────────────


def test_a_summary_counts_each_bucket() -> None:
    row = tab(
        filled=[{"label": "Email", "value": "a@b.test"}],
        needs_you=[{"label": "GPA", "why": "yours"}],
        not_filled=[{"label": "Salary", "why": "refused"}],
    )
    assert row.summary()["counts"] == {"filled": 1, "needs_you": 1, "not_filled": 1}


def test_a_summary_carries_the_questions_with_their_options() -> None:
    # These are what the caller answers, so the wording and the choices have
    # to survive intact.
    row = tab(questions=[Question(label="Visa status?", kind="select", options=["A", "B"])])
    question = row.summary()["questions"][0]
    assert question == {"label": "Visa status?", "kind": "select", "options": ["A", "B"]}


def test_a_summary_says_which_resume_and_why() -> None:
    row = tab(resume="ai-ml.pdf", resume_reason="matched machine learning in the title")
    out = row.summary()
    assert out["resume"] == "ai-ml.pdf"
    assert "machine learning" in out["resume_reason"]


# ── how many tabs may be open ───────────────────────────────────────────────


def test_a_finished_tab_frees_its_slot(runner: ApplyRunner) -> None:
    runner.concurrency = 2
    runner.tabs = {
        "a": tab(id="a", state=TabState.SUBMITTED),
        "b": tab(id="b", state=TabState.FAILED),
    }
    assert runner._free_slots() == 2


def test_a_blocked_tab_keeps_its_slot(runner: ApplyRunner) -> None:
    # It is waiting on an answer, not finished. Opening another in its place
    # would quietly abandon it.
    runner.concurrency = 2
    runner.tabs = {"a": tab(id="a", state=TabState.BLOCKED)}
    assert runner._free_slots() == 1


def test_slots_never_go_negative(runner: ApplyRunner) -> None:
    runner.concurrency = 1
    runner.tabs = {str(i): tab(id=str(i), state=TabState.FILLED) for i in range(5)}
    assert runner._free_slots() == 0


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        (1, 1),
        (5, 5),
        (MAX_CONCURRENCY, MAX_CONCURRENCY),
        # Each tab is a live page running an employer's scripts, so this is
        # not a throughput dial to be turned up.
        (99, MAX_CONCURRENCY),
        # Nothing asked for means the sensible number, never a stalled run.
        (None, DEFAULT_CONCURRENCY),
        (0, DEFAULT_CONCURRENCY),
        (-3, DEFAULT_CONCURRENCY),
    ],
)
def test_concurrency_is_clamped(asked: int | None, expected: int) -> None:
    assert clamp_concurrency(asked) == expected


# ── the status a caller reads ───────────────────────────────────────────────


def test_status_lifts_every_blocked_question_to_the_top(runner: ApplyRunner) -> None:
    # This is the list that has to be answered before the run can finish, so
    # it is not left buried inside each tab.
    runner.tabs = {
        "a": tab(id="a", state=TabState.BLOCKED, questions=[Question(label="Desired salary")]),
        "b": tab(
            id="b",
            title="Other role",
            state=TabState.BLOCKED,
            questions=[Question(label="Start date month")],
        ),
        "c": tab(id="c", state=TabState.FILLED),
    }
    status = runner.status()
    assert status["blocked"] == 2
    assert status["ready_to_submit"] == 1
    assert {q["label"] for q in status["questions"]} == {"Desired salary", "Start date month"}


def test_status_says_which_tab_each_question_came_from(runner: ApplyRunner) -> None:
    runner.tabs = {"a": tab(id="a", state=TabState.BLOCKED, questions=[Question(label="Why us?")])}
    question = runner.status()["questions"][0]
    assert question["tab"] == "a"
    assert question["url"] == "https://jobs.example.test/1"


def test_status_on_a_cold_runner_is_empty_rather_than_an_error(runner: ApplyRunner) -> None:
    status = runner.status()
    assert status["alive"] is False
    assert status["tabs"] == []
    assert status["questions"] == []


def test_a_filled_tab_is_the_only_one_counted_ready(runner: ApplyRunner) -> None:
    # needs_you means something is still missing, so it must not be offered
    # as ready to send.
    runner.tabs = {
        "a": tab(id="a", state=TabState.NEEDS_YOU),
        "b": tab(id="b", state=TabState.BLOCKED),
        "c": tab(id="c", state=TabState.SUBMITTED),
    }
    assert runner.status()["ready_to_submit"] == 0


# ── failures that need to be readable ───────────────────────────────────────


def test_a_missing_browser_says_how_to_install_it() -> None:
    hint = ApplyRunner._launch_hint("Executable doesn't exist at /x/chrome")
    assert "playwright install chromium" in hint


def test_a_locked_profile_says_what_to_close() -> None:
    # Left behind by a previous run, and the raw message does not say so.
    hint = ApplyRunner._launch_hint("Opening in existing browser session.")
    assert "locked" in hint
    assert "Close" in hint


def test_an_unrecognised_failure_is_passed_through() -> None:
    assert "disk is full" in ApplyRunner._launch_hint("disk is full")


# ── the filler it injects ───────────────────────────────────────────────────


def test_the_injected_bundle_contains_every_adapter() -> None:
    # Injected before the page's own scripts, which is what makes it immune
    # to an employer's content security policy.
    bundle = ApplyRunner._fill_bundle()
    for marker in ("workday", "greenhouse", "lever", "ashby", "generic"):
        assert f'id: "{marker}"' in bundle, marker
    assert "__jsFill" in bundle


def test_the_generic_adapter_registers_last() -> None:
    # A real adapter has to win over the fallback, and registration order is
    # what decides that.
    bundle = ApplyRunner._fill_bundle()
    assert bundle.index('id: "generic"') > bundle.index('id: "greenhouse"')


# ── one browser per process ─────────────────────────────────────────────────


def test_the_runner_is_a_singleton() -> None:
    # Two headed browsers working the same queue would apply twice.
    assert get_runner() is get_runner()


# ── a form that already holds the answer ────────────────────────────────────


def test_a_phone_without_the_country_code_is_the_same_number() -> None:
    # Workable kept "945-396-5740" from a previous visit where the bank
    # stores "+1 (945) 396-5740". Flagging that as a mismatch sends the
    # applicant to re-enter a number that is already right.
    assert _same_value("945-396-5740", "+1 (945) 396-5740") is True
    assert _same_value("+1 (945) 396-5740", "945-396-5740") is True


def test_a_different_number_is_still_a_mismatch() -> None:
    assert _same_value("945-396-5741", "+1 (945) 396-5740") is False


def test_short_numbers_are_not_matched_by_their_ending() -> None:
    # Otherwise "40" would count as "5740".
    assert _same_value("40", "5740") is False


def test_a_shorter_word_is_not_matched_by_its_ending() -> None:
    # The digit rule must not leak into text: "No" is not "Yes, no".
    assert _same_value("no", "yes, no") is False


# ── which postings this runner will open ────────────────────────────────────


def test_linkedin_is_never_opened() -> None:
    # Its terms forbid automated access, and the account is a real
    # professional identity worth far more than one application.
    for url in (
        "https://www.linkedin.com/jobs/view/4497383656",
        "https://linkedin.com/jobs/view/1",
        "https://in.linkedin.com/jobs/view/1",
    ):
        assert is_refused(url) is True, url


def test_an_employer_board_is_always_opened() -> None:
    for url in (
        "https://job-boards.greenhouse.io/acme/jobs/1",
        "https://jobs.lever.co/acme/x",
        "https://acme.wd1.myworkdayjobs.com/External/job/x",
    ):
        assert is_refused(url) is False, url


def test_a_lookalike_host_is_not_refused() -> None:
    # Blocking on a bare substring would also block a company that happens
    # to have those letters in its domain.
    assert is_refused("https://notlinkedin.com/jobs/1") is False
    assert is_refused("https://linkedin.com.evil.test/jobs/1") is False


def test_listing_sites_are_recognised_but_not_refused() -> None:
    # An aggregator is a sign-in wall in front of a form that lives on the
    # employer's own site, so it goes last rather than being dropped.
    assert is_aggregator("https://www.indeed.com/viewjob?jk=1") is True
    assert is_refused("https://www.indeed.com/viewjob?jk=1") is False
    assert is_aggregator("https://job-boards.greenhouse.io/acme/jobs/1") is False


def test_a_url_with_no_host_is_handled() -> None:
    assert is_refused("not a url") is False
    assert is_aggregator("") is False


# ── a tick box takes a choice, not prose ───────────────────────────────────


def test_a_yes_fits_a_tick_box() -> None:
    assert _fits_a_choice(["Yes", "I agree"]) is True


def test_an_email_address_does_not_fit_a_tick_box() -> None:
    # "Email me about similar jobs" matched the stored email address, and
    # the run was about to aim it at a marketing checkbox.
    assert _fits_a_choice(["someone@example.edu"]) is False


def test_a_url_does_not_fit_a_tick_box() -> None:
    assert _fits_a_choice(["https://example.com/x"]) is False


def test_a_paragraph_does_not_fit_a_tick_box() -> None:
    assert _fits_a_choice(["word " * 60]) is False


def test_one_usable_candidate_is_enough() -> None:
    # The filler walks the list, so a single fitting wording carries it.
    assert _fits_a_choice(["someone@example.edu", "Yes"]) is True


def test_nothing_at_all_does_not_fit() -> None:
    assert _fits_a_choice([]) is False
    assert _fits_a_choice(["", "   "]) is False
