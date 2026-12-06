"""
profile/gaps.py
───────────────
Questions a form asked that the answer bank had no field for.

Every application form asks at least one thing the bank has not seen. Until
now that question was reported in the overlay, typed by hand, and forgotten,
so the next form asked it again and cost the same minute. Over a few hundred
postings the same twenty questions get retyped a few hundred times.

``fieldmap.py`` already handles the neighbouring case: a field that **exists**
under a wording the bank did not recognise. This file handles the other one,
where no field exists yet, and it is deliberately a separate store because the
two need different treatment. A new wording can be accepted automatically. A
new question cannot, because answering it means deciding what is true.

Two rules the capture path keeps
────────────────────────────────

* **It never writes an answer.** Recording a gap records the *question*: the
  label, the control kind, the options offered, where it was seen. No value
  field exists on the record at all, so there is no path by which a form could
  cause something to be stored as the applicant's answer.
* **It records a question once, not once per form.** Deduplication is on the
  normalised label, with a count, so the questions that cost the most time sort
  to the top and get answered first.

Resolving a gap is the explicit step: ``answers gaps --resolve`` writes a real
field into the bank and drops the gap. That is where a human, or an assistant
with the profile in front of it, decides the answer.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from job_sentinel.profile.answers import FieldKind, normalise

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "DEFAULT_GAPS_PATH",
    "Gap",
    "GapLog",
    "load_gaps",
    "record_gaps",
    "save_gaps",
]

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_GAPS_PATH = _REPO_ROOT / "data" / "answer-gaps.json"

#: An options list is kept so a later answer can be checked against what the
#: form actually offers, but a long one is a country or university picker and
#: storing all of it helps nobody.
_MAX_OPTIONS = 25

#: Enough to recognise the posting later without turning the log into a second
#: copy of the tracker.
_MAX_SOURCES = 5


def _now() -> str:
    return datetime.now(tz=UTC).date().isoformat()


class Gap(BaseModel):
    """One question no stored field answers.

    Attributes
    ----------
    label:
        The visible label, as the form wrote it, kept verbatim so the wording
        can be read back when deciding the answer.
    key:
        The normalised label. Identity for deduplication.
    kind:
        The control, which decides what shape an answer has to take.
    options:
        What the form offered, when it offered a fixed set.
    seen:
        How many distinct forms have asked this. The reason to answer it.
    sources:
        A few postings that asked, newest first, for context when answering.
    """

    label: str
    key: str = ""
    kind: FieldKind = FieldKind.TEXT
    options: list[str] = Field(default_factory=list)
    seen: int = 1
    sources: list[str] = Field(default_factory=list)
    first_seen: str = ""
    last_seen: str = ""

    @property
    def is_free_text(self) -> bool:
        """True when answering this means writing prose rather than a fact.

        A textarea with no options is the "why this company" case. It cannot
        be derived from the profile and must not be invented, so the CLI
        flags it rather than suggesting anything.
        """
        return self.kind is FieldKind.TEXTAREA and not self.options


class GapLog(BaseModel):
    """Every unanswered question, with the newest wording kept."""

    version: int = 1
    updated: str = ""
    gaps: list[Gap] = Field(default_factory=list)

    def find(self, label: str) -> Gap | None:
        """The recorded gap matching *label*, by normalised text."""
        key = normalise(label)
        return next((g for g in self.gaps if g.key == key), None)

    def ranked(self) -> list[Gap]:
        """Gaps worth answering first: most frequently asked, then alphabetical.

        The tie-break is alphabetical rather than by date so the output is
        stable enough to diff between runs.
        """
        return sorted(self.gaps, key=lambda g: (-g.seen, g.key))

    def drop(self, label: str) -> bool:
        """Remove a gap once it has a real field. True when one went."""
        key = normalise(label)
        before = len(self.gaps)
        self.gaps = [g for g in self.gaps if g.key != key]
        return len(self.gaps) < before


def load_gaps(path: Path | None = None) -> GapLog:
    """Read the gap log, returning an empty one when there is no file yet."""
    target = path or DEFAULT_GAPS_PATH
    if not target.exists():
        return GapLog()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # A corrupt log is an inconvenience, not a reason to fail a filling
        # run. The questions will be recorded again on the next form.
        return GapLog()
    return GapLog.model_validate(raw)


def save_gaps(log: GapLog, path: Path | None = None) -> Path:
    """Write the gap log, newest state wins."""
    target = path or DEFAULT_GAPS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    log.updated = _now()
    target.write_text(
        json.dumps(log.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return target


def record_gaps(
    observed: Iterable[dict[str, object]],
    *,
    path: Path | None = None,
    log: GapLog | None = None,
) -> tuple[GapLog, int, int]:
    """Fold observed unanswered questions into the log.

    Returns the log, how many were new, and how many were already known.

    An entry with no usable label is dropped rather than stored under an empty
    key, where it would collide with every other such entry and make the log
    useless.
    """
    current = log if log is not None else load_gaps(path)
    by_key = {g.key: g for g in current.gaps}
    today = _now()
    added = 0
    bumped = 0

    for item in observed:
        label = str(item.get("label") or "").strip()
        key = normalise(label)
        if not key:
            continue

        try:
            kind = FieldKind(str(item.get("kind") or "text"))
        except ValueError:
            kind = FieldKind.TEXT

        raw_options = item.get("options") or []
        options = (
            [str(o) for o in raw_options][:_MAX_OPTIONS] if isinstance(raw_options, list) else []
        )
        source = str(item.get("url") or "").strip()

        existing = by_key.get(key)
        if existing is None:
            by_key[key] = Gap(
                label=label,
                key=key,
                kind=kind,
                options=options,
                seen=1,
                sources=[source] if source else [],
                first_seen=today,
                last_seen=today,
            )
            added += 1
            continue

        existing.seen += 1
        existing.last_seen = today
        # Keep the newest wording: an ATS that reworded the question is the one
        # the applicant will see next.
        existing.label = label or existing.label
        if options:
            existing.options = options
        if source and source not in existing.sources:
            existing.sources = [source, *existing.sources][:_MAX_SOURCES]
        bumped += 1

    current.gaps = list(by_key.values())
    return current, added, bumped
