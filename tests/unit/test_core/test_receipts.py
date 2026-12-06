"""Tests for the application receipt log.

Two things here are load-bearing. A receipt must never claim a field was
filled when it was not, because the whole purpose of the log is telling a
correct run from a plausible-looking one. And nothing a page sends can mark an
application submitted: that comes from the applicant alone.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from job_sentinel.core.receipts import (
    REDACTED,
    Outcome,
    Receipt,
    ReceiptLog,
    load_receipts,
    mark_submitted,
    record_receipt,
    save_receipts,
    summarise,
)

if TYPE_CHECKING:
    from pathlib import Path

URL = "https://boards.greenhouse.io/acme/jobs/1"


@pytest.fixture
def log_file(tmp_path: Path) -> Path:
    return tmp_path / "receipts.json"


def pass_over(url: str = URL, **kw: object) -> dict[str, object]:
    return {"url": url, "title": "Software Engineer Intern", "ats": "greenhouse", **kw}


def field(label: str, outcome: str = "filled", **kw: object) -> dict[str, object]:
    return {"label": label, "outcome": outcome, **kw}


# ── recording ───────────────────────────────────────────────────────────────


def test_a_pass_is_recorded_with_its_fields(log_file: Path) -> None:
    log, receipt = record_receipt(
        pass_over(fields=[field("Email", value="a@b.test"), field("GPA", "needs_you")]),
        path=log_file,
    )
    assert len(log.receipts) == 1
    assert receipt.counts == {"filled": 1, "needs_you": 1, "not_filled": 0}
    assert receipt.fields[0].value == "a@b.test"


def test_a_receipt_needs_a_url(log_file: Path) -> None:
    # Without one it cannot be tied to a posting, which is the only thing
    # that makes it worth keeping.
    with pytest.raises(ValueError, match="posting URL"):
        record_receipt({"title": "no url"}, path=log_file)


def test_a_second_pass_replaces_the_first_for_the_same_posting(log_file: Path) -> None:
    # Workday reports once per step. Keeping both would make the log mostly
    # first pages of forms.
    log, _ = record_receipt(pass_over(fields=[field("Email")]), path=log_file)
    log, second = record_receipt(
        pass_over(fields=[field("Email"), field("Phone")]), path=log_file, log=log
    )
    assert len(log.receipts) == 1
    assert len(second.fields) == 2


def test_a_different_posting_is_its_own_receipt(log_file: Path) -> None:
    log, _ = record_receipt(pass_over(fields=[field("Email")]), path=log_file)
    log, _ = record_receipt(pass_over("https://other.test/2"), path=log_file, log=log)
    assert len(log.receipts) == 2
    assert log.receipts[0].url == "https://other.test/2"  # newest first


def test_the_resume_and_its_reason_are_kept(log_file: Path) -> None:
    # A fallback nobody noticed is the likeliest cause of a bad send, so the
    # reason is stored alongside the variant.
    _, receipt = record_receipt(
        pass_over(resume="swe.pdf", resume_reason="matched backend in the title"),
        path=log_file,
    )
    assert receipt.resume == "swe.pdf"
    assert "backend" in receipt.resume_reason


# ── what a receipt refuses to claim ─────────────────────────────────────────


def test_a_value_on_an_unfilled_field_is_dropped(log_file: Path) -> None:
    # A field that did not take the value must not read as though it did.
    _, receipt = record_receipt(
        pass_over(fields=[field("Start date", "not_filled", value="2027-05-17")]),
        path=log_file,
    )
    assert receipt.fields[0].value == ""
    assert receipt.fields[0].outcome is Outcome.NOT_FILLED


def test_a_private_field_is_recorded_as_answered_without_its_value(log_file: Path) -> None:
    # The receipt proves the question was answered. Copying a GPA into a
    # second file to prove it is not worth doing.
    _, receipt = record_receipt(
        pass_over(fields=[field("GPA", value="3.9", private=True)]),
        path=log_file,
    )
    assert receipt.fields[0].value == REDACTED
    assert "3.9" not in json.dumps(receipt.model_dump(mode="json"))


def test_an_unknown_outcome_is_treated_as_needing_a_human(log_file: Path) -> None:
    # Never as filled. An unrecognised word must not become a claim.
    _, receipt = record_receipt(pass_over(fields=[field("X", "probably_fine")]), path=log_file)
    assert receipt.fields[0].outcome is Outcome.NEEDS_YOU


def test_a_long_answer_is_truncated_rather_than_stored_whole(log_file: Path) -> None:
    _, receipt = record_receipt(
        pass_over(fields=[field("Why us?", value="x" * 5000)]), path=log_file
    )
    assert len(receipt.fields[0].value) == 200


def test_a_field_with_no_label_is_dropped(log_file: Path) -> None:
    _, receipt = record_receipt(
        pass_over(fields=[field(""), field("  "), {"outcome": "filled"}]), path=log_file
    )
    assert receipt.fields == []


def test_junk_in_the_fields_list_does_not_break_the_pass(log_file: Path) -> None:
    _, receipt = record_receipt(
        pass_over(fields=["not a field", None, field("Email")]), path=log_file
    )
    assert [f.label for f in receipt.fields] == ["Email"]


def test_submitted_cannot_be_set_by_a_reported_pass(log_file: Path) -> None:
    # The filler never submits, so nothing it reports may say an application
    # was sent.
    _, receipt = record_receipt(pass_over(submitted=True), path=log_file)
    assert receipt.submitted is False


def test_a_rerun_keeps_an_applicant_marked_submission(log_file: Path) -> None:
    log, _ = record_receipt(pass_over(fields=[field("Email")]), path=log_file)
    log, _ = mark_submitted(URL, log=log)
    log, again = record_receipt(pass_over(fields=[field("Email")]), path=log_file, log=log)
    assert again.submitted is True


# ── reading it back ─────────────────────────────────────────────────────────


def test_a_pass_with_no_resume_needs_attention() -> None:
    # An application sent with no resume on it is the failure this log exists
    # to make visible, even when every text field filled.
    clean = Receipt(url=URL, fields=[])
    assert clean.needs_attention is True
    assert Receipt(url=URL, resume="swe.pdf").needs_attention is False


def test_a_refused_field_needs_attention_even_with_a_resume() -> None:
    receipt = Receipt(
        url=URL,
        resume="swe.pdf",
        fields=[{"label": "Start date", "outcome": "not_filled"}],  # type: ignore[list-item]
    )
    assert receipt.needs_attention is True


def test_failures_lists_only_the_passes_that_left_something() -> None:
    log = ReceiptLog(
        receipts=[
            Receipt(url="a", resume="swe.pdf"),
            Receipt(url="b", resume="swe.pdf", fields=[{"label": "X", "outcome": "not_filled"}]),  # type: ignore[list-item]
        ]
    )
    assert [r.url for r in log.failures()] == ["b"]


def test_worst_fields_names_the_label_the_forms_keep_refusing() -> None:
    # This is the actionable output: a label here is an adapter bug or a bad
    # stored wording, not a missing answer.
    refused = {"label": "Desired salary", "outcome": "not_filled"}
    once = {"label": "Pronouns", "outcome": "not_filled"}
    log = ReceiptLog(
        receipts=[
            Receipt(url="a", fields=[refused, once]),  # type: ignore[list-item]
            Receipt(url="b", fields=[refused]),  # type: ignore[list-item]
            Receipt(url="c", fields=[refused]),  # type: ignore[list-item]
        ]
    )
    assert log.worst_fields()[0] == ("Desired salary", 3)


def test_worst_fields_ignores_fields_that_only_needed_a_human() -> None:
    log = ReceiptLog(
        receipts=[Receipt(url="a", fields=[{"label": "GPA", "outcome": "needs_you"}])]  # type: ignore[list-item]
    )
    assert log.worst_fields() == []


def test_the_summary_counts_passes_resumes_and_fields() -> None:
    log = ReceiptLog(
        receipts=[
            Receipt(
                url="a",
                resume="swe.pdf",
                submitted=True,
                fields=[{"label": "Email", "outcome": "filled"}],  # type: ignore[list-item]
            ),
            Receipt(url="b", fields=[{"label": "GPA", "outcome": "needs_you"}]),  # type: ignore[list-item]
        ]
    )
    totals = summarise(log.receipts)
    assert totals["passes"] == 2
    assert totals["submitted"] == 1
    assert totals["with_resume"] == 1
    assert totals["need_attention"] == 1
    assert totals["filled"] == 1
    assert totals["needs_you"] == 1


# ── marking a submission ────────────────────────────────────────────────────


def test_marking_a_submission_reports_whether_it_landed(log_file: Path) -> None:
    log, _ = record_receipt(pass_over(), path=log_file)
    log, moved = mark_submitted(URL, log=log)
    assert moved is True
    assert log.find(URL).submitted is True  # type: ignore[union-attr]

    _, missed = mark_submitted("https://nowhere.test", log=log)
    assert missed is False


# ── persistence ─────────────────────────────────────────────────────────────


def test_a_saved_log_round_trips(log_file: Path) -> None:
    log, _ = record_receipt(
        pass_over(resume="ai-ml.pdf", fields=[field("Email", value="a@b.test")]), path=log_file
    )
    save_receipts(log, log_file)

    back = load_receipts(log_file)
    assert back.receipts[0].resume == "ai-ml.pdf"
    assert back.receipts[0].fields[0].value == "a@b.test"
    assert back.updated


def test_a_missing_file_is_an_empty_log(tmp_path: Path) -> None:
    assert load_receipts(tmp_path / "nope.json").receipts == []


def test_a_corrupt_log_does_not_fail_a_filling_run(log_file: Path) -> None:
    log_file.write_text("{ not json", encoding="utf-8")
    assert load_receipts(log_file).receipts == []


def test_a_log_of_the_wrong_shape_is_also_survivable(log_file: Path) -> None:
    log_file.write_text('{"receipts": "a string"}', encoding="utf-8")
    assert load_receipts(log_file).receipts == []


def test_saving_creates_the_directory(tmp_path: Path) -> None:
    target = tmp_path / "fresh" / "receipts.json"
    save_receipts(ReceiptLog(), target)
    assert target.is_file()


def test_the_log_is_bounded(log_file: Path) -> None:
    # It is read whole on every write, and a few hundred applications is the
    # point of the project.
    log = ReceiptLog(receipts=[Receipt(url=f"https://x.test/{i}") for i in range(1500)])
    save_receipts(log, log_file)
    assert len(load_receipts(log_file).receipts) == 1000
