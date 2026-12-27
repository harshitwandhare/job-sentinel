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

import asyncio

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
    form_fields,
    get_runner,
    has_application_form,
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
    runner._pages = {"a": object()}  # type: ignore[dict-item]
    assert runner._free_slots() == 1


def test_slots_never_go_negative(runner: ApplyRunner) -> None:
    runner.concurrency = 1
    runner.tabs = {str(i): tab(id=str(i), state=TabState.FILLED) for i in range(5)}
    runner._pages = dict.fromkeys(runner.tabs, object())  # type: ignore[arg-type]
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


# ── what the runner writes to disk ──────────────────────────────────────────


def test_a_new_answer_lands_in_the_bank_under_its_wording(runner: ApplyRunner) -> None:
    from job_sentinel.profile import load_answers

    runner._remember("Desired salary", "120000", "text")
    bank = load_answers(runner._answers_path)
    stored = next(f for f in bank.fields if f.id == "desired_salary")
    assert stored.value == "120000"
    assert "desired salary" in stored.match


def test_answering_again_updates_the_field_instead_of_duplicating_it(
    runner: ApplyRunner,
) -> None:
    from job_sentinel.profile import load_answers

    runner._remember("Desired salary", "120000", "text")
    runner._remember("Desired salary", "130000", "text")
    ids = [f.id for f in load_answers(runner._answers_path).fields]
    assert ids.count("desired_salary") == 1
    bank = load_answers(runner._answers_path)
    assert next(f for f in bank.fields if f.id == "desired_salary").value == "130000"


def test_a_blank_answer_is_kept_as_the_applicants_own(runner: ApplyRunner) -> None:
    # Leaving a question empty on purpose has to be remembered, or the filler
    # reads it as a stored answer it failed to apply.
    from job_sentinel.profile import load_answers

    runner._remember("Gender", "  ", "text")
    bank = load_answers(runner._answers_path)
    stored = next(f for f in bank.fields if f.id == "gender")
    assert stored.value is None
    assert "gender" in bank.private


def test_giving_a_value_to_a_private_field_takes_it_off_the_private_list(
    runner: ApplyRunner,
) -> None:
    from job_sentinel.profile import load_answers

    runner._remember("Gender", "", "text")
    runner._remember("Gender", "Female", "text")
    bank = load_answers(runner._answers_path)
    assert "gender" not in bank.private
    assert next(f for f in bank.fields if f.id == "gender").value == "Female"


def test_an_unknown_control_kind_falls_back_to_text(runner: ApplyRunner) -> None:
    from job_sentinel.profile import FieldKind, load_answers

    runner._remember("Favourite colour", "green", "no-such-kind")
    bank = load_answers(runner._answers_path)
    assert next(f for f in bank.fields if f.id == "favourite_colour").kind == FieldKind.TEXT


def test_unanswered_questions_are_recorded_as_gaps(runner: ApplyRunner) -> None:
    from job_sentinel.profile import load_gaps

    blocked = tab(
        adapter="greenhouse",
        questions=[Question(label="Why do you want to work here?", kind="textarea")],
    )
    runner._record_gaps(blocked)
    log = load_gaps(runner._gaps_path)
    gap = log.find("Why do you want to work here?")
    assert gap is not None


def test_a_tab_with_no_questions_leaves_no_gap_file(runner: ApplyRunner) -> None:
    runner._record_gaps(tab())
    assert not runner._gaps_path.exists()


def test_a_receipt_lists_each_field_with_its_outcome(runner: ApplyRunner) -> None:
    from job_sentinel.core.receipts import load_receipts

    done = tab(
        adapter="lever",
        company="Acme",
        filled=[{"label": "Email", "value": "a@b.test"}],
        needs_you=[{"label": "Cover letter", "why": "no stored answer"}],
        not_filled=[{"label": "Phone", "why": "the box rejected it"}],
    )
    runner._write_receipt(done)
    receipt = load_receipts(runner._receipts_path).find(done.url)
    assert receipt is not None
    outcomes = {f.label: f.outcome for f in receipt.fields}
    assert outcomes == {"Email": "filled", "Cover letter": "needs_you", "Phone": "not_filled"}


def test_marking_an_unknown_url_submitted_writes_nothing(runner: ApplyRunner) -> None:
    runner._mark_submitted(tab())
    assert not runner._receipts_path.exists()


# ── the queue after a submit ────────────────────────────────────────────────


class _SubmittablePage:
    """Just enough of a page for one trusted click on a submit button."""

    def __init__(self) -> None:
        self.mouse = self

    async def evaluate(self, script: str, *_args: object) -> object:
        return "Submit" if "scrollIntoView" in script else {"x": 1, "y": 1}

    async def click(self, _x: int, _y: int) -> None:
        return None

    async def wait_for_timeout(self, _ms: int) -> None:
        return None


async def test_submitting_opens_the_next_queued_posting(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []

    async def fake_open(tab: Tab) -> None:
        opened.append(tab.url)

    monkeypatch.setattr(runner, "_open", fake_open)
    runner.concurrency = 1
    runner.tabs = {"a1": tab(state=TabState.FILLED)}
    runner._pages = {"a1": _SubmittablePage()}  # type: ignore[dict-item]
    runner._pending = [{"url": "https://jobs.example.test/2"}]

    assert (await runner.submit("a1"))["ok"] is True
    await asyncio.gather(*runner._refills)

    assert opened == ["https://jobs.example.test/2"]
    assert runner.status()["waiting"] == 0


# ── controls on a tab ───────────────────────────────────────────────────────


class _Page:
    """A page that records being closed and answers evaluate() from a script."""

    def __init__(self, answers: object = None) -> None:
        self.answers = answers
        self.closed = False

    async def evaluate(self, _script: str, *_args: object) -> object:
        return self.answers

    async def screenshot(self, **_kw: object) -> bytes:
        return b"png"

    async def close(self) -> None:
        self.closed = True


async def test_skipping_fails_the_tab_and_closes_its_page(runner: ApplyRunner) -> None:
    page = _Page()
    runner.concurrency = 1
    runner.tabs = {"a1": tab(state=TabState.FILLED)}
    runner._pages = {"a1": page}  # type: ignore[dict-item]

    await runner.skip("a1")

    assert runner.tabs["a1"].state is TabState.FAILED
    assert runner.tabs["a1"].note == "skipped"
    assert page.closed is True
    assert "a1" not in runner._pages


async def test_skipping_an_unknown_tab_is_an_error(runner: ApplyRunner) -> None:
    with pytest.raises(LookupError):
        await runner.skip("nope")


async def test_rescan_needs_an_open_page(runner: ApplyRunner) -> None:
    runner.tabs = {"a1": tab()}
    with pytest.raises(LookupError):
        await runner.rescan("a1")


async def test_screenshot_returns_the_bytes_and_needs_an_open_page(runner: ApplyRunner) -> None:
    runner._pages = {"a1": _Page()}  # type: ignore[dict-item]
    assert await runner.screenshot("a1") == b"png"
    with pytest.raises(LookupError):
        await runner.screenshot("gone")


async def test_submit_on_a_missing_or_finished_tab_does_nothing(runner: ApplyRunner) -> None:
    assert (await runner.submit("gone"))["ok"] is False

    runner.tabs = {"a1": tab(state=TabState.SUBMITTED)}
    runner._pages = {"a1": _Page()}  # type: ignore[dict-item]
    result = await runner.submit("a1")
    assert result["ok"] is False
    assert "already" in result["reason"]


async def test_submit_with_no_submit_button_says_so(runner: ApplyRunner) -> None:
    runner.tabs = {"a1": tab(state=TabState.FILLED)}
    runner._pages = {"a1": _Page(answers=None)}  # type: ignore[dict-item]

    result = await runner.submit("a1")

    assert result["ok"] is False
    assert runner.tabs["a1"].state is TabState.FILLED


async def test_recheck_on_a_submitted_tab_is_not_ready(runner: ApplyRunner) -> None:
    runner.tabs = {"a1": tab(state=TabState.SUBMITTED)}
    runner._pages = {"a1": _Page()}  # type: ignore[dict-item]
    assert (await runner.recheck("a1"))["ready"] is False
    with pytest.raises(LookupError):
        await runner.recheck("gone")


async def test_recheck_marks_a_tab_ready_once_everything_is_answered(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_paint(_tab: Tab) -> None:
        return None

    monkeypatch.setattr(runner, "_paint", no_paint)
    t = tab(state=TabState.NEEDS_YOU, needs_you=[{"label": "Cover letter"}])
    runner.tabs = {"a1": t}
    runner._pages = {"a1": _Page(answers=["Cover letter"])}  # type: ignore[dict-item]

    result = await runner.recheck("a1")

    assert result == {"ready": True, "answered": ["Cover letter"]}
    assert t.state is TabState.FILLED
    assert t.filled == [{"label": "Cover letter", "value": "(you typed this)"}]


async def test_recheck_counts_what_is_still_empty(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_paint(_tab: Tab) -> None:
        return None

    monkeypatch.setattr(runner, "_paint", no_paint)
    t = tab(
        state=TabState.NEEDS_YOU,
        needs_you=[{"label": "Essay", "why": "free text"}],
        not_filled=[{"label": "Portfolio", "why": "no answer"}],
    )
    runner.tabs = {"a1": t}
    runner._pages = {"a1": _Page(answers=["Portfolio"])}  # type: ignore[dict-item]

    result = await runner.recheck("a1")

    assert result["ready"] is False
    assert t.note == "1 still empty"


# ── is this an application form, or a job board? ────────────────────────────
#
# Every case here comes from the live run of 2026-12-17, where two postings
# reported their site's search widgets as the application's questions.


def _f(label: str, i: int = 0) -> dict[str, object]:
    return {"i": i, "label": label, "kind": "text"}


def test_a_posting_page_is_not_a_form() -> None:
    # PACCAR's advert, exactly as the scan read it.
    fields = [
        _f("Search by Keyword", 0),
        _f("Search by Location", 1),
        _f("Select how often (in days) to receive an alert:", 2),
    ]
    assert has_application_form(fields) is False
    assert form_fields(fields) == []


def test_a_language_picker_is_not_a_form() -> None:
    # GreenLancer's advert. One control, and the form is a click away.
    assert has_application_form([_f("Display language")]) is False


def test_a_form_that_asks_who_you_are_is_a_form() -> None:
    assert has_application_form([_f("First name"), _f("Search by Keyword")]) is True


def test_an_email_box_is_enough() -> None:
    assert has_application_form([_f("Email")]) is True


def test_many_questions_count_even_without_a_name_box() -> None:
    # A later step of a multi-page form asks none of the identity questions.
    fields = [_f(f"Question {n}", n) for n in range(6)]
    assert has_application_form(fields) is True


def test_a_handful_of_unknown_controls_is_not_enough() -> None:
    assert has_application_form([_f(f"Question {n}", n) for n in range(3)]) is False


def test_the_sites_own_widgets_never_reach_the_plan() -> None:
    fields = [_f("First name", 0), _f("Search by Keyword", 1), _f("Email", 2)]
    assert [item["i"] for item in form_fields(fields)] == [0, 2]


def test_an_unlabelled_control_is_dropped() -> None:
    assert form_fields([{"i": 0, "label": ""}, {"i": 1}]) == []


# ── a tab whose page went away ──────────────────────────────────────────────


def test_a_closed_tab_stops_holding_its_slot(runner: ApplyRunner) -> None:
    # A run of one with a tab the applicant closed used to stall for ever:
    # the tab still counted as busy, so nothing new ever opened.
    runner.concurrency = 1
    runner.tabs = {"a1": tab(state=TabState.NEEDS_YOU)}
    runner._pages = {}
    assert runner._free_slots() == 1


def test_an_open_tab_still_holds_its_slot(runner: ApplyRunner) -> None:
    runner.concurrency = 1
    runner.tabs = {"a1": tab(state=TabState.NEEDS_YOU)}
    runner._pages = {"a1": object()}  # type: ignore[dict-item]
    assert runner._free_slots() == 0


def test_status_says_which_tabs_are_still_open(runner: ApplyRunner) -> None:
    runner.tabs = {"a1": tab(), "a2": tab(id="a2")}
    runner._pages = {"a1": object()}  # type: ignore[dict-item]
    by_id = {t["id"]: t for t in runner.status()["tabs"]}
    assert by_id["a1"]["page_open"] is True
    assert by_id["a2"]["page_open"] is False


async def test_closing_a_tab_keeps_the_posting_and_says_so(runner: ApplyRunner) -> None:
    runner.tabs = {"a1": tab(state=TabState.FILLED)}
    runner._pages = {"a1": object()}  # type: ignore[dict-item]

    await runner._closed("a1")

    assert "a1" in runner.tabs
    assert runner.tabs["a1"].state is TabState.NEEDS_YOU
    assert "Reopen it" in runner.tabs["a1"].note
    assert "a1" not in runner._pages


async def test_closing_a_submitted_tab_changes_nothing(runner: ApplyRunner) -> None:
    runner.tabs = {"a1": tab(state=TabState.SUBMITTED, note="you submitted this one")}
    runner._pages = {"a1": object()}  # type: ignore[dict-item]

    await runner._closed("a1")

    assert runner.tabs["a1"].state is TabState.SUBMITTED
    assert runner.tabs["a1"].note == "you submitted this one"


async def test_reopening_fills_the_form_again(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []

    async def fake_open(t: Tab) -> None:
        opened.append(t.url)
        t.state = TabState.FILLED

    monkeypatch.setattr(runner, "_open", fake_open)
    runner.tabs = {
        "a1": tab(
            state=TabState.NEEDS_YOU,
            note="you closed this tab. Reopen it to fill the form again.",
            filled=[{"label": "First name", "value": "Harshit"}],
        )
    }

    summary = await runner.reopen("a1")

    assert opened == ["https://jobs.example.test/1"]
    assert summary["state"] == TabState.FILLED.value
    # Nothing typed into the old page survived the close, so the record of
    # what was filled cannot survive it either.
    assert summary["filled"] == []


async def test_reopening_an_unknown_tab_is_an_error(runner: ApplyRunner) -> None:
    with pytest.raises(LookupError):
        await runner.reopen("nope")


# ── the page changed under a tab ────────────────────────────────────────────


class _LivePage:
    """Just enough page for the navigation listener."""

    def __init__(self, url: str) -> None:
        self.url = url

    def is_closed(self) -> bool:
        return False


async def test_a_reload_fills_the_form_again(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Everything in the form is gone after a reload, and so is the overlay.
    filled: list[str] = []
    monkeypatch.setattr(runner, "_dismiss_banner", _noop)
    monkeypatch.setattr(runner, "_reach_form", _noop)
    monkeypatch.setattr(runner, "_fill", lambda t: _record(filled, t.id))

    here = "https://jobs.example.test/1"
    runner.tabs = {"a1": tab(state=TabState.FILLED, scanned_url=here, updated=0.0)}
    runner._pages = {"a1": _LivePage(here)}  # type: ignore[dict-item]

    await runner._revisit("a1")

    assert filled == ["a1"]


async def test_our_own_navigation_does_not_fill_twice(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    filled: list[str] = []
    monkeypatch.setattr(runner, "_dismiss_banner", _noop)
    monkeypatch.setattr(runner, "_reach_form", _noop)
    monkeypatch.setattr(runner, "_fill", lambda t: _record(filled, t.id))

    here = "https://jobs.example.test/1"
    runner.tabs = {"a1": tab(state=TabState.FILLED, scanned_url=here)}
    runner._pages = {"a1": _LivePage(here)}  # type: ignore[dict-item]

    await runner._revisit("a1")

    assert filled == []


async def test_a_hop_to_another_page_fills_however_recent(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PACCAR's advert hands off to SuccessFactors a second after the advert
    # was scanned. The debounce alone swallowed it.
    filled: list[str] = []
    monkeypatch.setattr(runner, "_dismiss_banner", _noop)
    monkeypatch.setattr(runner, "_reach_form", _noop)
    monkeypatch.setattr(runner, "_fill", lambda t: _record(filled, t.id))

    runner.tabs = {"a1": tab(state=TabState.NEEDS_YOU, scanned_url="https://jobs.example.test/1")}
    runner._pages = {"a1": _LivePage("https://careers.other.test/apply")}  # type: ignore[dict-item]

    await runner._revisit("a1")

    assert filled == ["a1"]


async def test_a_submitted_tab_is_never_filled_again(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    filled: list[str] = []
    monkeypatch.setattr(runner, "_fill", lambda t: _record(filled, t.id))
    runner.tabs = {"a1": tab(state=TabState.SUBMITTED, scanned_url="x", updated=0.0)}
    runner._pages = {"a1": _LivePage("https://jobs.example.test/thanks")}  # type: ignore[dict-item]

    await runner._revisit("a1")

    assert filled == []


async def _noop(*_a, **_k) -> None:
    return None


async def _record(into: list[str], value: str) -> None:
    into.append(value)


# ── the row that could never be cleared ─────────────────────────────────────


class _NoUploadPage:
    """A form with no file input anywhere on it."""

    def __init__(self) -> None:
        self.url = "https://jobs.example.test/1"

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, script, *_a):
        return None

    async def wait_for_timeout(self, _ms) -> None:
        return None


async def test_a_page_with_no_resume_field_does_not_block_submit(
    runner: ApplyRunner, tmp_path
) -> None:
    # This is what kept the panel on "I have filled these, check again" for
    # ever: a needs-you row naming a field that is not on the page, which
    # recheck can never clear, so the tab never reached "filled" and the
    # Submit button was never offered.
    from job_sentinel.profile import AnswerBank, save_answers

    resume = tmp_path / "Resume.pdf"
    resume.write_bytes(b"%PDF-1.4\n")
    bank = AnswerBank(resume_root=str(tmp_path), resume_default="Resume.pdf")
    save_answers(bank, runner._answers_path)

    t = tab()
    runner.tabs = {t.id: t}
    runner._pages = {t.id: _NoUploadPage()}  # type: ignore[dict-item]

    await runner._attach_resume(t)

    assert t.needs_you == []
    assert t.resume_reason == "no resume field on this page"


# ── opening the queue ───────────────────────────────────────────────────────


async def test_a_refused_site_fails_its_tab_without_opening_it(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []

    async def fake_open(t: Tab) -> None:
        opened.append(t.url)

    monkeypatch.setattr(runner, "_open", fake_open)
    runner._pending = [{"url": "https://www.linkedin.com/jobs/view/1", "title": "Intern"}]

    await runner._pump()

    (failed,) = runner.tabs.values()
    assert failed.state is TabState.FAILED
    assert "not driven by this tool" in failed.note
    assert opened == []


async def test_a_page_that_will_not_open_fails_only_its_own_tab(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_open(t: Tab) -> None:
        if t.url.endswith("/bad"):
            msg = "navigation timed out"
            raise RuntimeError(msg)
        runner._pages[t.id] = object()  # type: ignore[assignment]
        t.state = TabState.FILLED

    monkeypatch.setattr(runner, "_open", fake_open)
    runner.concurrency = 2
    runner._pending = [
        {"url": "https://jobs.example.test/bad"},
        {"url": "https://jobs.example.test/good"},
    ]

    await runner._pump()

    by_url = {t.url: t for t in runner.tabs.values()}
    assert by_url["https://jobs.example.test/bad"].state is TabState.FAILED
    assert by_url["https://jobs.example.test/bad"].note == "navigation timed out"
    assert by_url["https://jobs.example.test/good"].state is TabState.FILLED


async def test_the_queue_waits_for_a_free_slot(
    runner: ApplyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_open(t: Tab) -> None:
        runner._pages[t.id] = object()  # type: ignore[assignment]
        t.state = TabState.FILLED

    monkeypatch.setattr(runner, "_open", fake_open)
    runner.concurrency = 1
    runner._pending = [
        {"url": "https://jobs.example.test/1"},
        {"url": "https://jobs.example.test/2"},
    ]

    await runner._pump()

    assert len(runner.tabs) == 1
    assert [p["url"] for p in runner._pending] == ["https://jobs.example.test/2"]
