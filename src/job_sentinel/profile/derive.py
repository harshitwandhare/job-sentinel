"""
profile/derive.py
─────────────────
Turn the profile into answers for the questions forms actually ask.

The answer bank started as a flat list of settled answers, which is right for
"are you authorized to work" and useless for the half of an application that
asks for structured history. A Workday form wants employer, job title, start
month, start year, end month, end year and a description, for each of three
jobs, and then the same again for each degree. None of that should be typed
into a second file by hand: it is already in ``profile.yaml``, which is the
thing the resume is built from, so it is already kept correct.

So this file derives those answers. Running it again after editing the profile
regenerates them, and nothing hand-written is lost: derived fields carry a
marker and only derived fields are replaced.

Two problems it has to solve
────────────────────────────

**Repetition.** A form asks "Employer" three times. The derived fields are
numbered (``employer_1``, ``employer_2``) and also matched without a number,
so the first block fills from the plain wording and later blocks from
"Employer 2", "Employer #3", "Company Name (2)" and the rest. Where a form
repeats the *same* label with no number at all, the caller counts occurrences
and asks for the numbered field: see ``indexed_label``.

**Shape.** "Aug 2026" is one date in the profile and four answers on a form:
a month name, a year, sometimes ``08/2026`` and sometimes ``2026-08-01``.
A degree is one line in the profile and three answers on a form: the type
("Master's Degree"), the field ("Computer Science"), and the full title.
Every shape a form might want is derived, because a value in the wrong shape
is rejected and then looks like a missing answer.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from job_sentinel.profile.answers import AnswerBank, AnswerField, FieldKind, normalise

if TYPE_CHECKING:
    from job_sentinel.profile.models import Education, Experience, Profile

__all__ = [
    "DERIVED_NOTE",
    "derive_fields",
    "index_of",
    "indexed_label",
    "merge_derived",
    "split_degree",
    "split_month_year",
]

#: Marks a field this module owns. Regenerating replaces only these, so an
#: answer typed by hand, or learned from a form, is never clobbered.
DERIVED_NOTE = "derived from profile.yaml"

#: How many history blocks to derive. Forms rarely ask for more, and every
#: extra one is dead weight in the bank.
_MAX_BLOCKS = 4

_MONTHS = {
    "jan": "January",
    "feb": "February",
    "mar": "March",
    "apr": "April",
    "may": "May",
    "jun": "June",
    "jul": "July",
    "aug": "August",
    "sep": "September",
    "oct": "October",
    "nov": "November",
    "dec": "December",
}
_MONTH_NUMBER = {name: f"{i:02d}" for i, name in enumerate(_MONTHS.values(), start=1)}

#: "Employer 2", "Employer #2", "Employer (2)", "Employer - 2", "2nd Employer".
_TRAILING_INDEX = re.compile(r"[\s#(\[-]*\b(\d{1,2})\b[)\]]*\s*$")
_LEADING_ORDINAL = re.compile(r"^\s*(\d{1,2})(?:st|nd|rd|th)?\b")

#: Degree wordings a form offers, longest first so "Master of Science" is not
#: read as a bachelor's because both contain "of".
_DEGREE_TYPES: tuple[tuple[str, str], ...] = (
    ("doctor of philosophy", "Doctorate"),
    ("ph.d", "Doctorate"),
    ("phd", "Doctorate"),
    ("master of science", "Master's Degree"),
    ("master of engineering", "Master's Degree"),
    ("master of business", "Master's Degree"),
    ("master of arts", "Master's Degree"),
    ("master", "Master's Degree"),
    ("bachelor of engineering", "Bachelor's Degree"),
    ("bachelor of science", "Bachelor's Degree"),
    ("bachelor of technology", "Bachelor's Degree"),
    ("bachelor of arts", "Bachelor's Degree"),
    ("bachelor", "Bachelor's Degree"),
    ("associate", "Associate's Degree"),
    ("diploma", "Diploma"),
)


def index_of(label: str) -> int:
    """Which repeat of a question *label* is, counting from one.

    A form with one history block writes "Employer". One with three writes
    "Employer 2" or "2nd Employer". An unnumbered label is the first block,
    which is why this returns 1 rather than 0: there is no zeroth employer.
    """
    text = normalise(label)
    if not text:
        return 1
    trailing = _TRAILING_INDEX.search(text)
    if trailing:
        return max(1, int(trailing.group(1)))
    leading = _LEADING_ORDINAL.match(text)
    if leading:
        return max(1, int(leading.group(1)))
    return 1


def indexed_label(label: str, occurrence: int) -> str:
    """Name the *occurrence*-th appearance of an unnumbered *label*.

    Workday repeats "Job Title" verbatim for every job, so position is the
    only thing distinguishing them. The caller counts, and this builds the
    wording the derived fields are matched on.
    """
    if occurrence <= 1:
        return label
    return f"{label} {occurrence}"


def split_month_year(value: str) -> tuple[str, str]:
    """Split "Aug 2026" into ("August", "2026"). Empty parts when unparsable.

    "Present" and "Current" have no date in them, and a form asking for an
    end year on a current job wants the box left alone, not the word
    "Present" typed into a year field.
    """
    text = str(value or "").strip()
    if not text or text.lower() in {"present", "current", "now", "ongoing"}:
        return "", ""
    month = ""
    for prefix, name in _MONTHS.items():
        if re.search(rf"\b{prefix}", text, flags=re.IGNORECASE):
            month = name
            break
    year_match = re.search(r"\b(19|20)\d{2}\b", text)
    return month, year_match.group(0) if year_match else ""


def split_degree(degree: str) -> tuple[str, str]:
    """Split a degree line into its type and its field of study.

    "Master of Science in Computer Science (Intelligent Systems track)" gives
    ("Master's Degree", "Computer Science"). Forms ask for those separately
    and offer the type as a dropdown, so the stored wording has to be the one
    a dropdown is likely to carry.
    """
    text = str(degree or "").strip()
    if not text:
        return "", ""
    lowered = text.lower()
    kind = next((label for token, label in _DEGREE_TYPES if token in lowered), "")

    field = ""
    after_in = re.search(r"\bin\s+(.+)$", text, flags=re.IGNORECASE)
    if after_in:
        field = after_in.group(1)
    # A parenthesised track is a detail of the degree, not the field itself,
    # and a form's field-of-study list will not contain it.
    field = re.sub(r"\s*\([^)]*\)\s*$", "", field).strip(" ,.")
    return kind, field


def _field(
    field_id: str,
    match: list[str],
    value: str,
    *,
    kind: FieldKind = FieldKind.TEXT,
    options: list[str] | None = None,
) -> AnswerField | None:
    """One derived field, or None when there is nothing to say."""
    if not value.strip():
        return None
    return AnswerField(
        id=field_id,
        match=[normalise(m) for m in match if m.strip()],
        kind=kind,
        value=value,
        options=options or [],
        note=DERIVED_NOTE,
    )


def _suffixes(n: int) -> list[str]:
    """The ways a form writes the *n*-th repeat of a question."""
    if n <= 1:
        return [""]
    return [f" {n}", f" #{n}", f" ({n})", f" - {n}"]


def _numbered(bases: list[str], n: int) -> list[str]:
    """Every wording of *bases* for block *n*."""
    return [f"{base}{suffix}" for base in bases for suffix in _suffixes(n)]


def _experience_fields(job: Experience, n: int) -> list[AnswerField]:
    """Answers for one job."""
    start_month, start_year = split_month_year(job.start)
    end_month, end_year = split_month_year(job.end)
    current = not end_year and str(job.end or "").strip().lower() in {
        "present",
        "current",
        "now",
        "ongoing",
    }

    out: list[AnswerField | None] = [
        _field(
            f"employer_{n}",
            _numbered(
                ["employer", "company", "company name", "current company", "organization"], n
            ),
            job.company,
        ),
        _field(
            f"job_title_{n}",
            # Not a bare "position", "title" or "role". "This position may
            # require access to information subject to export control" is a
            # citizenship question, and a bare trigger answered it with a
            # job title on a live form.
            _numbered(
                ["job title", "position title", "current title", "job role", "your title"], n
            ),
            job.role,
        ),
        _field(
            f"job_location_{n}",
            # Not "work location": that is where someone wants to work, and
            # a past employer's city is the wrong answer to it.
            _numbered(["company location", "employer location", "job location"], n),
            job.location,
        ),
        _field(
            f"job_start_month_{n}",
            _numbered(["employment start date month", "from month", "start month"], n),
            start_month,
            kind=FieldKind.SELECT,
        ),
        _field(
            f"job_start_year_{n}",
            _numbered(["employment start date year", "from year", "start year"], n),
            start_year,
        ),
        _field(
            f"job_start_{n}",
            _numbered(["employment start date", "date started", "employed from"], n),
            _as_date(start_month, start_year),
            kind=FieldKind.DATE,
            options=_date_shapes(start_month, start_year),
        ),
        _field(
            f"job_end_month_{n}",
            _numbered(["employment end date month", "to month", "end month"], n),
            end_month,
            kind=FieldKind.SELECT,
        ),
        _field(
            f"job_end_year_{n}",
            _numbered(["employment end date year", "to year", "end year"], n),
            end_year,
        ),
        _field(
            f"job_end_{n}",
            _numbered(["employment end date", "date ended", "employed until"], n),
            _as_date(end_month, end_year),
            kind=FieldKind.DATE,
            options=_date_shapes(end_month, end_year),
        ),
        _field(
            f"job_current_{n}",
            _numbered(["i currently work here", "currently work here", "current job"], n),
            "Yes" if current else "No",
            kind=FieldKind.CHECKBOX if current else FieldKind.RADIO,
            options=["Yes", "No"],
        ),
    ]
    # The first bullet is the one-line summary of the role, which is what a
    # "description" box wants. The whole list would overflow most of them.
    if job.bullets:
        out.append(
            _field(
                f"job_description_{n}",
                _numbered(["role description", "job description", "responsibilities"], n),
                job.bullets[0],
                kind=FieldKind.TEXTAREA,
            )
        )
    return [f for f in out if f is not None]


def _education_fields(school: Education, n: int) -> list[AnswerField]:
    """Answers for one degree."""
    kind, subject = split_degree(school.degree)
    start_month, start_year = split_month_year(school.start)
    end_month, end_year = split_month_year(school.end)

    out: list[AnswerField | None] = [
        _field(
            f"school_{n}",
            _numbered(["school", "university", "college", "institution", "school name"], n),
            school.institution,
        ),
        _field(
            f"degree_type_{n}",
            _numbered(["degree", "degree type", "degree level", "level of education"], n),
            kind,
            kind=FieldKind.SELECT,
            # A form's list might say any of these, and the filler tries them
            # in order until one of them is on offer.
            options=_degree_wordings(kind),
        ),
        _field(
            f"field_of_study_{n}",
            _numbered(["field of study", "discipline", "major", "course", "concentration"], n),
            subject,
            options=[subject, f"{subject} (CS)"] if subject == "Computer Science" else [],
        ),
        _field(
            f"degree_title_{n}",
            _numbered(["degree name", "qualification", "degree earned"], n),
            school.degree,
        ),
        _field(
            f"school_location_{n}",
            _numbered(["school location", "university location"], n),
            school.location,
        ),
        _field(
            f"education_start_month_{n}",
            _numbered(["education start date month"], n),
            start_month,
            kind=FieldKind.SELECT,
        ),
        _field(
            f"education_start_year_{n}",
            _numbered(["education start date year"], n),
            start_year,
        ),
        _field(
            f"education_end_month_{n}",
            _numbered(["education end date month", "graduation month"], n),
            end_month,
            kind=FieldKind.SELECT,
        ),
        _field(
            f"education_end_year_{n}",
            _numbered(["education end date year", "graduation year"], n),
            end_year,
        ),
        _field(
            f"graduation_date_{n}",
            _numbered(
                [
                    "graduation date",
                    "expected graduation",
                    "anticipated graduation",
                    "date of graduation",
                ],
                n,
            ),
            _as_date(end_month, end_year),
            kind=FieldKind.DATE,
            options=_date_shapes(end_month, end_year),
        ),
    ]
    return [f for f in out if f is not None]


def _degree_wordings(kind: str) -> list[str]:
    """Other ways a dropdown might word the same degree level."""
    extras = {
        "Master's Degree": [
            "Master's Degree",
            "Masters",
            "Master",
            "Master of Science",
            "MS",
            "Graduate Degree",
        ],
        "Bachelor's Degree": [
            "Bachelor's Degree",
            "Bachelors",
            "Bachelor",
            "BS",
            "BE",
            "Undergraduate Degree",
        ],
        "Doctorate": ["Doctorate", "PhD", "Ph.D.", "Doctoral Degree"],
    }
    return extras.get(kind, [kind] if kind else [])


def _location_wordings(location: str) -> list[str]:
    """The same place, written the ways a location picker offers it.

    A profile says "Richardson, TX" and Greenhouse's list says "Richardson,
    Texas, United States". Neither contains the other, so an exact match
    finds nothing. The city on its own is a prefix of every longer form a
    picker uses, which is what makes it land.
    """
    text = str(location or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in text.split(",") if p.strip()]
    wordings = [text]
    if len(parts) > 1:
        # City first, because a picker's entries all begin with it.
        wordings.append(parts[0])
    return list(dict.fromkeys(w for w in wordings if w))


def _as_date(month: str, year: str) -> str:
    """An ISO-ish date from a month name and a year, or empty."""
    if not month or not year:
        return ""
    return f"{year}-{_MONTH_NUMBER[month]}-01"


def _date_shapes(month: str, year: str) -> list[str]:
    """The same date written the ways different forms accept it."""
    if not month or not year:
        return []
    mm = _MONTH_NUMBER[month]
    return [f"{year}-{mm}-01", f"{mm}/{year}", f"{mm}/01/{year}", f"{month} {year}"]


def _basics_fields(profile: Profile) -> list[AnswerField]:
    """Answers that come straight off the top of the profile."""
    basics = profile.basics
    if basics is None:
        return []
    name = str(basics.name or "").strip()
    parts = name.split()
    out: list[AnswerField | None] = [
        _field("full_name", ["full name", "name", "legal name", "your name"], name),
        _field("first_name", ["first name", "given name", "forename"], parts[0] if parts else ""),
        _field(
            "last_name",
            ["last name", "surname", "family name"],
            " ".join(parts[1:]) if len(parts) > 1 else "",
        ),
        _field("email", ["email address", "email", "e mail"], str(basics.email or "")),
        _field("phone", ["phone number", "phone", "mobile", "telephone"], str(basics.phone or "")),
        _field(
            "location",
            # Not a bare "location". "Preferred Work Location" is a choice
            # between a company's offices, and where he lives is not an
            # answer to it.
            ["current location", "where are you based", "your location", "home location"],
            str(basics.location or ""),
            options=_location_wordings(str(basics.location or "")),
        ),
        _field(
            "headline",
            ["headline", "professional headline", "tagline", "one line about you"],
            str(basics.headline or ""),
        ),
        # The profile summary is the same paragraph the resume opens with, so
        # a form asking for a summary gets the version already reviewed
        # rather than something written on the spot.
        _field(
            "summary",
            ["summary", "professional summary", "about you", "tell us about yourself", "bio"],
            str(basics.summary or ""),
            kind=FieldKind.TEXTAREA,
        ),
    ]
    for link in basics.links or []:
        label = normalise(str(getattr(link, "label", "") or ""))
        url = str(getattr(link, "url", "") or "")
        if not label or not url:
            continue
        out.append(_field(f"link_{label.replace(' ', '_')}", [label, f"{label} url"], url))
    return [f for f in out if f is not None]


def derive_fields(profile: Profile, *, max_blocks: int = _MAX_BLOCKS) -> list[AnswerField]:
    """Every answer derivable from *profile*, newest history first.

    Experience and education are already stored newest first, which is the
    order a form's first block wants: "Current employer" is job one.
    """
    out = _basics_fields(profile)
    for n, job in enumerate(profile.experience[:max_blocks], start=1):
        out.extend(_experience_fields(job, n))
    for n, school in enumerate(profile.education[:max_blocks], start=1):
        out.extend(_education_fields(school, n))
    return out


def merge_derived(bank: AnswerBank, derived: list[AnswerField]) -> tuple[AnswerBank, int, int]:
    """Fold derived answers into *bank*. Returns the bank, added, replaced.

    A field the applicant wrote, or one learned from a form, is never
    touched: only fields this module previously wrote are replaced. That is
    what makes regenerating after a profile edit safe to do at any time.
    """
    by_id = {f.id: f for f in bank.fields}
    added = 0
    replaced = 0
    for field in derived:
        existing = by_id.get(field.id)
        if existing is None:
            by_id[field.id] = field
            added += 1
        elif existing.note == DERIVED_NOTE:
            by_id[field.id] = field
            replaced += 1
        # else: hand-written or learned, and it wins.
    bank.fields = list(by_id.values())
    return bank, added, replaced
