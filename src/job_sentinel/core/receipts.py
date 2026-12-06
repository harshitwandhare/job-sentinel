"""
core/receipts.py
────────────────
What an application run actually did, per posting.

Everything upstream of this file is about deciding what to put in a form. None
of it recorded what went in. The overlay showed a filling pass and then the tab
closed, so a wrong answer, a resume that never attached, or an adapter quietly
answering the wrong question was invisible until a rejection arrived weeks
later with no way to connect the two.

A receipt is the record of one pass: the posting, the ATS, which resume was
attached, and every field with what happened to it. It is the only thing in the
repository that can answer "is this filling forms correctly", which is the
question that decides whether running a queue of a few hundred is a good idea
or an expensive mistake.

Three decisions worth knowing about
───────────────────────────────────

* **Values are stored, unlike in the gap log.** ``gaps.py`` refuses values
  because its whole purpose is capturing questions, and a form that could
  smuggle an answer in could write the applicant's bank. A receipt is the
  opposite: without the value it cannot answer what was sent. The value is
  capped and a field the bank marked private is recorded as answered without
  its content, so a receipt log is not a second copy of the sensitive answers.
* **A later pass replaces an earlier one for the same posting.** Forms are
  multi-step and a run re-scans. Keeping every pass would make the log mostly
  duplicates of the first page of a Workday form.
* **A corrupt log never fails a run.** Same trade as the gap log: losing the
  record is better than losing the application.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "DEFAULT_RECEIPTS_PATH",
    "FieldOutcome",
    "Outcome",
    "Receipt",
    "ReceiptLog",
    "load_receipts",
    "mark_submitted",
    "record_receipt",
    "save_receipts",
    "summarise",
]

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_RECEIPTS_PATH = _REPO_ROOT / "data" / "receipts.json"

#: Long enough for a date, a name, a URL or a short answer. A cover-letter
#: textarea is not worth keeping in full: the receipt says it was answered,
#: and the form itself holds the text.
_MAX_VALUE = 200

#: A few hundred applications is the point of this project, and the log is
#: read whole on every write, so it is bounded. Oldest go first.
_MAX_RECEIPTS = 1000

#: Stands in for a private field's answer. The receipt still proves the field
#: was answered, without copying a GPA or an address into a second file.
REDACTED = "(answered, not recorded)"


class Outcome(StrEnum):
    """What happened to one field in a pass."""

    FILLED = "filled"
    #: A private field, or a question with no stored answer. The applicant's
    #: next action is the same either way: type it.
    NEEDS_YOU = "needs_you"
    #: A value existed and the form did not take it. This is the bucket worth
    #: reading: it means an adapter or a label is wrong.
    NOT_FILLED = "not_filled"


class FieldOutcome(BaseModel):
    """One field, and what the pass did with it."""

    label: str
    outcome: Outcome = Outcome.NEEDS_YOU
    #: What went in. Empty for anything not filled, and redacted for a field
    #: the bank marks private.
    value: str = ""
    #: Why it needs a human, or why it did not land. Empty when it just worked.
    reason: str = ""
    kind: str = "text"


class Receipt(BaseModel):
    """One filling pass over one posting."""

    url: str
    title: str = ""
    company: str = ""
    ats: str = ""
    at: str = ""
    #: The resume variant that was attached, or empty when none was.
    resume: str = ""
    #: Why that variant, straight from the routing rules. Worth storing: a
    #: fallback that nobody noticed is the likeliest cause of a bad send.
    resume_reason: str = ""
    fields: list[FieldOutcome] = Field(default_factory=list)
    #: Set by the applicant afterwards, never by the filler.
    submitted: bool = False

    @property
    def counts(self) -> dict[str, int]:
        """How many fields landed in each bucket."""
        out = {o.value: 0 for o in Outcome}
        for f in self.fields:
            out[f.outcome.value] += 1
        return out

    @property
    def needs_attention(self) -> bool:
        """True when this pass left something a human has to finish.

        A missing resume counts. An application sent without one is the
        failure this whole file exists to make visible.
        """
        counts = self.counts
        return bool(counts["needs_you"] or counts["not_filled"] or not self.resume)


class ReceiptLog(BaseModel):
    """Every recorded pass, newest first."""

    version: int = 1
    updated: str = ""
    receipts: list[Receipt] = Field(default_factory=list)

    def find(self, url: str) -> Receipt | None:
        """The most recent pass over *url*."""
        return next((r for r in self.receipts if r.url == url), None)

    def failures(self) -> list[Receipt]:
        """Passes that left something undone, newest first.

        This is the list to read before running a queue again. Every entry is
        either a form the adapters handle badly or an application that should
        not be sent as it stands.
        """
        return [r for r in self.receipts if r.needs_attention]

    def worst_fields(self, limit: int = 20) -> list[tuple[str, int]]:
        """Labels that failed to fill most often, worst first.

        A label here is a bug report: the answer existed and the form did not
        take it, so either the adapter or the stored wording is wrong.
        """
        tally: dict[str, int] = {}
        for receipt in self.receipts:
            for field in receipt.fields:
                if field.outcome is Outcome.NOT_FILLED:
                    tally[field.label] = tally.get(field.label, 0) + 1
        return sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]


def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def load_receipts(path: Path | None = None) -> ReceiptLog:
    """Read the receipt log, returning an empty one when there is no file."""
    target = path or DEFAULT_RECEIPTS_PATH
    if not target.exists():
        return ReceiptLog()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # Same trade as the gap log: a damaged record is not worth failing a
        # filling run over.
        return ReceiptLog()
    try:
        return ReceiptLog.model_validate(raw)
    except ValueError:
        return ReceiptLog()


def save_receipts(log: ReceiptLog, path: Path | None = None) -> Path:
    """Write the receipt log. Returns the path."""
    target = path or DEFAULT_RECEIPTS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    log.updated = _now()
    log.receipts = log.receipts[:_MAX_RECEIPTS]
    target.write_text(
        json.dumps(log.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return target


def _field_from(item: dict[str, Any]) -> FieldOutcome | None:
    """Build one field outcome from what a filling pass reported."""
    label = str(item.get("label") or "").strip()
    if not label:
        return None
    try:
        outcome = Outcome(str(item.get("outcome") or "needs_you"))
    except ValueError:
        outcome = Outcome.NEEDS_YOU

    if outcome is not Outcome.FILLED:
        value = ""
    elif item.get("private"):
        value = REDACTED
    else:
        value = str(item.get("value") or "")[:_MAX_VALUE]

    return FieldOutcome(
        label=label,
        outcome=outcome,
        value=value,
        reason=str(item.get("reason") or "")[:_MAX_VALUE],
        kind=str(item.get("kind") or "text"),
    )


def record_receipt(
    observed: dict[str, Any],
    *,
    path: Path | None = None,
    log: ReceiptLog | None = None,
) -> tuple[ReceiptLog, Receipt]:
    """Fold one reported pass into the log and return it with the new receipt.

    A pass with no URL is refused: without one the receipt cannot be tied to a
    posting, which is the only thing that makes it useful later.
    """
    url = str(observed.get("url") or "").strip()
    if not url:
        msg = "a receipt needs the posting URL"
        raise ValueError(msg)

    raw_fields = observed.get("fields") or []
    fields = [
        built
        for item in (raw_fields if isinstance(raw_fields, list) else [])
        if isinstance(item, dict) and (built := _field_from(item)) is not None
    ]

    receipt = Receipt(
        url=url,
        title=str(observed.get("title") or ""),
        company=str(observed.get("company") or ""),
        ats=str(observed.get("ats") or ""),
        at=_now(),
        resume=str(observed.get("resume") or ""),
        resume_reason=str(observed.get("resume_reason") or "")[:_MAX_VALUE],
        fields=fields,
    )

    current = log if log is not None else load_receipts(path)
    # A multi-step form reports once per step. The latest pass is the truth,
    # and keeping both would make the log mostly first pages.
    previous = current.find(url)
    if previous is not None:
        receipt.submitted = previous.submitted
    current.receipts = [receipt, *(r for r in current.receipts if r.url != url)]
    return current, receipt


def mark_submitted(
    url: str,
    *,
    path: Path | None = None,
    log: ReceiptLog | None = None,
) -> tuple[ReceiptLog, bool]:
    """Record that the applicant submitted this one. True when a receipt moved.

    Only ever called from the applicant saying so. Nothing in the filler
    reaches this, by design: see the submit rules in ``extension/background.js``.
    """
    current = log if log is not None else load_receipts(path)
    receipt = current.find(url)
    if receipt is None:
        return current, False
    receipt.submitted = True
    return current, True


def summarise(receipts: Iterable[Receipt]) -> dict[str, int]:
    """Totals across a set of receipts, for a one-line status."""
    out = {"passes": 0, "submitted": 0, "with_resume": 0, "need_attention": 0}
    totals = {o.value: 0 for o in Outcome}
    for receipt in receipts:
        out["passes"] += 1
        out["submitted"] += int(receipt.submitted)
        out["with_resume"] += int(bool(receipt.resume))
        out["need_attention"] += int(receipt.needs_attention)
        for key, value in receipt.counts.items():
            totals[key] += value
    return {**out, **totals}
