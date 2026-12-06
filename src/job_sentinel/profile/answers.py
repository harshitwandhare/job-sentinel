"""
profile/answers.py
──────────────────
The answer bank: every question an application form asks, answered once.

Application forms ask the same thirty questions in slightly different words.
Typing them again per application is where the time goes, and where mistakes
get made on the questions that matter most.

Matching is on the **visible label text**, not on a CSS selector. Workday
tenants ship very different DOM for identical questions, so "Are you legally
authorized to work in the United States?" is stable where ``#input-7`` is not.
A field matches when any of its ``match`` phrases appears in the normalised
label, longest phrase first so a specific question beats a general one.

Two things this file deliberately does not hold:

* **Secrets.** No passwords, no GPA, no street address. Fields the user must
  answer in person are listed in ``private`` and the filler skips them.
* **Judgement.** ``never_claim`` records what must not go on an application.
  It exists so the resume routing and any generated free text can be checked
  against it, not so anything is auto-approved.
"""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

__all__ = [
    "DEFAULT_ANSWERS_PATH",
    "AnswerBank",
    "AnswerField",
    "FieldKind",
    "ResumeRoute",
    "contains_phrase",
    "example_answers",
    "is_date_part",
    "load_answers",
    "save_answers",
]

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ANSWERS_PATH = _REPO_ROOT / "data" / "answers.yaml"

#: Dropped outright rather than turned into a space, so "U.S." normalises to
#: "us" and "bachelor's" to "bachelors". Replacing them would give "u s" and
#: "bachelor s", and a phrase like "us citizen" would then never match.
#: Written by codepoint: a literal curly apostrophe here is indistinguishable
#: from a straight one when reading the source.
_ELIDE = {ord(c): None for c in (".", "'", chr(0x2019), chr(0x00B4), "`")}
_PUNCT = re.compile(r"[^a-z0-9 ]+")
_SPACE = re.compile(r"\s+")

#: A title keyword is strong evidence; a body keyword is weak. Every posting's
#: body mentions the whole stack, so "machine learning is a plus" at the foot
#: of a backend req must not outvote "Backend Engineer" in the title.
_TITLE_WEIGHT = 3
_BODY_WEIGHT = 1

#: A derived field that belongs to one history block.
_INDEXED_ID = re.compile(r"_\d{1,2}$")

#: A trailing block number in a label, as forms write it.
_INDEX_SUFFIX = re.compile(r"[\s#(\[-]*\d{1,2}[)\]]*\s*$")


def normalise(label: str) -> str:
    """Lower-case a form label and strip punctuation so phrases match reliably.

    Form labels carry asterisks, colons, non-breaking spaces and stray markup,
    none of which should decide whether a question is recognised.
    """
    folded = label.casefold().translate(_ELIDE)
    return _SPACE.sub(" ", _PUNCT.sub(" ", folded)).strip()


def is_date_part(label: str) -> bool:
    """True when *label* asks for one component of a date, not a date.

    Exported because the learned field map resolves labels on its own, and a
    wording taught once must not be able to put a whole date into a month
    dropdown later. The shape rule outranks anything learned.
    """
    return bool(_DATE_PART.search(normalise(label)))


def contains_phrase(haystack: str, needle: str) -> bool:
    """True when *needle* appears in *haystack* on whole-word boundaries.

    Plain substring matching is wrong for short tokens: a rule written to catch
    "ai" would also fire on "chair" and "said", quietly routing the wrong
    resume. Both arguments are expected to be normalised already.
    """
    if not needle:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None


#: Labels that ask for one component of a date rather than a date.
#:
#: Greenhouse splits its education dates into "Start date month" and "Start
#: date year". A stored date answers neither: the month control would reject
#: "2027-05-17" and the year box would take it whole. Found on a live form,
#: where a stored availability date was about to be typed into a school date.
_DATE_PART = re.compile(r"\b(month|year|day)$")


class FieldKind(StrEnum):
    """How the browser filler should enter a value."""

    TEXT = "text"
    TEXTAREA = "textarea"
    SELECT = "select"
    RADIO = "radio"
    CHECKBOX = "checkbox"
    DATE = "date"
    FILE = "file"


class AnswerField(BaseModel):
    """One question and its settled answer.

    Attributes
    ----------
    id:
        Stable slug, used in logs and by the learned field map.
    match:
        Phrases to look for in a normalised label. Any one matching is enough.
    kind:
        How to enter it.
    value:
        The answer. ``None`` means the user answers it in person.
    options:
        For a select or radio, acceptable option texts in order of
        preference, so the filler can pick the closest one a given form
        actually offers.

        **Every one of them must be true.** The filler walks the list until
        it finds one the form offers, so an entry that contradicts ``value``
        is not an alternative wording, it is a wrong answer waiting for a
        form that happens to list it first. A veteran-status field briefly
        carried "I identify as one or more of the classifications of a
        protected veteran" alongside "I am not a protected veteran"; on a
        form offering only the former it would have put a false statement on
        a federal self-identification form. Declining to answer is a valid
        entry. Asserting the opposite of the answer is not.
    note:
        Why the answer is what it is. Shown in the overlay, never submitted.
    """

    id: str
    match: list[str] = Field(default_factory=list)
    kind: FieldKind = FieldKind.TEXT
    value: str | None = None
    options: list[str] = Field(default_factory=list)
    note: str = ""

    @property
    def answerable(self) -> bool:
        """True when this field carries a value the filler may enter."""
        return self.value is not None and self.value != ""


class ResumeRoute(BaseModel):
    """Which resume a posting gets, and why.

    The reason is not decoration. A silently wrong resume is invisible once
    the application is sent, so the overlay names the variant and what matched
    before anything is attached.
    """

    file: str | None = None
    matched: list[str] = Field(default_factory=list)
    reason: str = ""
    #: True when two rules scored equally and the default broke the tie.
    ambiguous: bool = False
    #: True when nothing matched at all and the declared default was used.
    fallback: bool = False

    @property
    def confident(self) -> bool:
        """True when one rule won outright on its own evidence."""
        return bool(self.file) and not self.ambiguous and not self.fallback


class AnswerBank(BaseModel):
    """Every stored answer, plus the rules that govern using them."""

    version: int = 1
    updated: str = ""
    #: Where ``resume_routing`` paths are relative to. Kept here rather than in
    #: settings because it only means anything alongside the routing it serves,
    #: and a resume library usually lives outside this repository.
    resume_root: str = ""
    fields: list[AnswerField] = Field(default_factory=list)
    private: list[str] = Field(default_factory=list)
    resume_routing: list[dict[str, Any]] = Field(default_factory=list)
    #: Used when nothing routes, or when two rules tie. Declared rather than
    #: inferred: falling back to whichever rule happens to be first is how a
    #: machine-learning posting quietly gets the general resume.
    resume_default: str = ""
    never_claim: list[str] = Field(default_factory=list)

    # ── Lookup ────────────────────────────────────────────────────────────────

    def find(self, label: str) -> AnswerField | None:
        """Return the field whose phrasing best fits *label*, or None.

        The longest matching phrase wins, so "are you a us citizen or permanent
        resident" does not get answered by a field matching the bare word
        "citizen".
        """
        text = normalise(label)
        if not text:
            return None

        asks_for_part = is_date_part(label)

        best: tuple[int, AnswerField] | None = None
        for field in self.fields:
            if asks_for_part and field.kind is FieldKind.DATE:
                # A whole date cannot answer "Start date month". Leaving it
                # unanswered puts it in front of the applicant; answering it
                # puts a wrong value in a form nobody reads again.
                continue
            for phrase in field.match:
                needle = normalise(phrase)
                if contains_phrase(text, needle) and (best is None or len(needle) > best[0]):
                    best = (len(needle), field)
        return best[1] if best else None

    def find_repeated(self, label: str, occurrence: int = 1) -> AnswerField | None:
        """Like :meth:`find`, but for a question a form asks more than once.

        Workday repeats "Job Title" verbatim for every job it wants, so the
        wording alone cannot say which one is being asked for. The caller
        counts the occurrences in one scan and passes the position.

        A numbered wording in the label itself wins over the position, since
        a form that writes "Employer 2" means the second employer wherever it
        happens to sit on the page. Falling back to the plain field would
        answer every block with the current job, which is worse than leaving
        the later ones empty: three identical employers on one application
        looks like a person who does not check their own form.
        """
        from job_sentinel.profile.derive import index_of

        written = index_of(label)
        wanted = written if written > 1 else max(1, occurrence)
        if wanted <= 1:
            return self.find(label)

        # Find the field for this block by its own wording, then check it
        # belongs to the block asked for. Searching for "employer 9" instead
        # would match the field matching "employer", because matching is on
        # a phrase appearing in the label, and answer every block with the
        # current job.
        base = _INDEX_SUFFIX.sub("", normalise(label)).strip()
        found = self.find(base)
        if found is None:
            return None
        if found.id.endswith(f"_{wanted}"):
            return found

        # The blocks of one question share their wording and differ only in
        # the number on the end of the id.
        stem = _INDEXED_ID.sub("", found.id)
        for candidate in self.fields:
            if candidate.id == f"{stem}_{wanted}":
                return candidate

        # Nothing for this block. Falling back to the one before it would put
        # the current job in all three employer boxes.
        return None if _INDEXED_ID.search(found.id) else found

    def is_private(self, field_id: str) -> bool:
        """True when this field must be left for the user to answer."""
        return field_id in self.private

    def resume_for(self, job_title: str) -> str | None:
        """Return the resume path whose routing rule matches *job_title*."""
        text = normalise(job_title)
        for rule in self.resume_routing:
            triggers = rule.get("match", [])
            if any(contains_phrase(text, normalise(str(t))) for t in triggers):
                return str(rule.get("file", "")) or None
        return None

    def route_resume(self, job_title: str, description: str = "") -> ResumeRoute:
        """Pick a resume for a posting and say why.

        Scored rather than first-match. A posting titled "Software Engineer
        Intern, Machine Learning" matches both rules, and whichever rule the
        file happens to list first should not decide it.

        The title counts for more than the description because every posting's
        body mentions the whole stack. "Experience with machine learning is a
        plus" at the bottom of a backend req is not a machine-learning role,
        and weighting the two equally routes it as one.
        """
        title_text = normalise(job_title)
        body_text = normalise(description)

        best: ResumeRoute | None = None
        best_score = 0
        tied = False

        for rule in self.resume_routing:
            file = str(rule.get("file", "")) or None
            if not file:
                continue
            hits: list[str] = []
            score = 0
            for trigger in rule.get("match", []):
                needle = normalise(str(trigger))
                if not needle:
                    continue
                if contains_phrase(title_text, needle):
                    score += _TITLE_WEIGHT
                    hits.append(needle)
                elif contains_phrase(body_text, needle):
                    score += _BODY_WEIGHT
                    hits.append(needle)
            if score == 0:
                continue
            if score > best_score:
                best_score, tied = score, False
                best = ResumeRoute(file=file, matched=hits)
            elif score == best_score:
                tied = True

        if best is None:
            return ResumeRoute(
                file=self.resume_default or None,
                reason=(
                    "nothing in the title or description matched a routing rule"
                    if self.resume_default
                    else "nothing matched and no default resume is set"
                ),
                fallback=True,
            )

        if tied:
            # Two rules fit equally well. Say so rather than flipping a coin:
            # the applicant can override in one click, but only if told.
            return ResumeRoute(
                file=self.resume_default or best.file,
                matched=best.matched,
                reason="two routing rules scored equally, so the default was used",
                ambiguous=True,
            )

        where = "the title" if best_score >= _TITLE_WEIGHT else "the description"
        best.reason = f"matched {', '.join(sorted(set(best.matched)))} in {where}"
        return best

    def resume_path_for(self, job_title: str) -> Path | None:
        """The routed resume as a path on disk, when ``resume_root`` is set.

        Returns None when nothing routes or no root is configured, so the
        caller can say "pick one yourself" instead of inventing a location.
        """
        picked = self.resume_for(job_title)
        if not picked or not self.resume_root:
            return None
        return Path(self.resume_root).expanduser() / picked


# ── Persistence ───────────────────────────────────────────────────────────────


def load_answers(path: Path | None = None) -> AnswerBank:
    """Load the answer bank, returning an empty one when the file is absent."""
    path = path or DEFAULT_ANSWERS_PATH
    if not path.is_file():
        return AnswerBank()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AnswerBank.model_validate(data)


def example_answers() -> AnswerBank:
    """A small, realistic bank to seed a new install.

    Placeholders only. Mirrors :func:`job_sentinel.profile.store.example_profile`
    so ``answers init`` has something to write that is obviously meant to be
    edited rather than submitted.
    """
    return AnswerBank(
        version=1,
        updated="",
        fields=[
            AnswerField(
                id="legal_name",
                match=["legal name", "full legal name"],
                kind=FieldKind.TEXT,
                value="Your Full Name",
            ),
            AnswerField(
                id="email",
                match=["email address", "email"],
                kind=FieldKind.TEXT,
                value="you@example.edu",
                note="Use the same address on the resume, the form and any referral email.",
            ),
            AnswerField(
                id="authorized_to_work",
                match=["legally authorized to work", "are you authorized to work"],
                kind=FieldKind.RADIO,
                value="Yes",
                options=["Yes", "No"],
            ),
            AnswerField(
                id="requires_sponsorship",
                match=["require sponsorship", "now or in the future require sponsorship"],
                kind=FieldKind.RADIO,
                value=None,
                note="Answer honestly. The form's certification covers this one.",
            ),
            AnswerField(
                id="gpa",
                match=["gpa", "grade point average"],
                kind=FieldKind.TEXT,
                value=None,
                note="Left blank on purpose. Read it off your transcript, never guess.",
            ),
        ],
        private=["gpa", "requires_sponsorship"],
        resume_routing=[
            {"match": ["software engineer", "sde"], "file": "resumes/swe.pdf"},
            {"match": ["machine learning", "ai"], "file": "resumes/ai-ml.pdf"},
        ],
    )


def save_answers(bank: AnswerBank, path: Path | None = None) -> Path:
    """Write the answer bank as block-style YAML. Returns the path."""
    path = path or DEFAULT_ANSWERS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            bank.model_dump(mode="json"),
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ),
        encoding="utf-8",
    )
    return path
