"""Cheap pre-filter: is this posting even the right kind of job?

``eligibility`` answers "may the user apply", by reading the posting and
finding what it excludes. That is a different question from "should the user
apply", and the two were conflated for a while: an optical engineering role in
San Diego excludes nobody, so it screened clean and went straight into the
apply queue next to a backend internship.

This module answers the second question from the listing row alone, before any
network call. It is deliberately title-and-location only. Anything needing the
posting body belongs in ``eligibility``.

Three gates, in the order they are cheapest to decide:

* **discipline** — the title names a field the user does not work in.
* **seniority** — the title is a staff or director role, which the startup
  boards return in bulk for an "engineer" query.
* **country** — every listed location is outside the US, which an F-1 student
  on CPT cannot take.
* **employer** — a defense prime, which needs a clearance no F-1 student can
  hold. This one is judged on the employer rather than the title, because
  "Networking and Machine Learning Research Intern" at RTX reads as a perfect
  match and is a permanent no.
* **language** — the title demands a language the user does not speak.

The employer and language gates run before everything else, priority titles
included. A clearance requirement is not something a good title rescues.

``PRIORITY_TITLES`` runs before the discipline gate because the two overlap.
"Forward Deployed Engineer Intern (HR Technology)" is a real posting and one of
the better fits available, and a bare ``\\bHR\\b`` match throws it away.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "DEFENSE_EMPLOYERS",
    "Relevance",
    "RelevanceVerdict",
    "is_relevant",
]


class Relevance(StrEnum):
    """Whether a listing row is worth the cost of reading the full posting."""

    RELEVANT = "relevant"
    OFF_TOPIC = "off_topic"


@dataclass(frozen=True)
class RelevanceVerdict:
    """Why a row was kept or dropped. ``reason`` is empty when kept."""

    relevance: Relevance
    reason: str = ""
    evidence: str = ""

    def __bool__(self) -> bool:
        return self.relevance is Relevance.RELEVANT


# ── Country ───────────────────────────────────────────────────────────────────

# Matched as whole words against each location string. A row is dropped only
# when EVERY location is non-US, so "London, UK; Austin, TX" survives.
NON_US_PLACES: tuple[str, ...] = (
    "UK",
    "United Kingdom",
    "England",
    "Scotland",
    "Wales",
    "Ireland",
    "Canada",
    "Ontario",
    "Quebec",
    "Alberta",
    "British Columbia",
    "Toronto",
    "Montreal",
    "Vancouver",
    "Ottawa",
    "Waterloo",
    "Markham",
    "Mississauga",
    "India",
    "Bangalore",
    "Bengaluru",
    "Hyderabad",
    "Pune",
    "Chennai",
    "Gurgaon",
    "Noida",
    "Mumbai",
    "Delhi",
    "Germany",
    "France",
    "Israel",
    "Japan",
    "Singapore",
    "Australia",
    "Netherlands",
    "Spain",
    "Poland",
    "Mexico",
    "Brazil",
    "Taiwan",
    "Korea",
    "China",
    "Switzerland",
    "Sweden",
    "Norway",
    "Denmark",
    "Italy",
    "Belgium",
    "Austria",
    "Finland",
    "Portugal",
    "Czech",
    "Romania",
    "Hungary",
    "Philippines",
    "Vietnam",
    "Thailand",
    "Malaysia",
    "Indonesia",
    "Argentina",
    "Chile",
    "Colombia",
    "Costa Rica",
    "Egypt",
    "UAE",
    "Saudi",
    "Turkey",
    "Greece",
    "New Zealand",
    "South Africa",
    "Nigeria",
    "Kenya",
)

_NON_US = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(re.escape(p) for p in NON_US_PLACES) + r")(?![A-Za-z])",
    re.I,
)

# Phrases that put a role back in the US even next to a foreign city.
_US_HINT = re.compile(
    r"\b(?:USA|U\.S\.A?\.?|United States|Remote \(US\)|US Remote|Worldwide|"
    r"Anywhere|Multiple Locations)\b",
    re.I,
)


# ── Employer ──────────────────────────────────────────────────────────────────

#: Employers whose internships sit behind a US clearance or ITAR. Ported from
#: the scan tooling, which had carried this list for months while the pipeline
#: had no employer gate at all: RTX queued on 2026-12-17 because its Workday
#: answered 429, so the posting body was never read and nothing else looked at
#: the name on the row.
DEFENSE_EMPLOYERS: tuple[str, ...] = (
    "RTX",
    "Raytheon",
    "Northrop",
    "Lockheed",
    "General Dynamics",
    "ManTech",
    "Draper",
    "Johns Hopkins",
    "Shield AI",
    "Anduril",
    "Skydio",
    "Sierra Space",
    "Leidos",
    "BAE",
    "L3Harris",
    "Booz Allen",
    "MITRE",
    "Sandia",
    "Los Alamos",
    "Battelle",
    "Space Dynamics",
    "Aerospace Corp",
    "Parsons",
    "SAIC",
    "Peraton",
    "CACI",
    "Applied Research",
    "Naval",
    "Air Force",
    "Blue Origin",
    "Apex",
    "First Resonance",
    "Muon",
    "REGENT",
    "Stratolaunch",
    "Neros",
    "Firefly",
    "Kratos",
    "AeroVironment",
    "Epirus",
    "Extant Aerospace",
    "Sierra Nevada",
    "Vectrus",
    "Amentum",
    "Huntington Ingalls",
)

_DEFENSE = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(re.escape(e) for e in DEFENSE_EMPLOYERS) + r")(?![A-Za-z])",
    re.I,
)


# ── Language ──────────────────────────────────────────────────────────────────

#: A title naming a language the user does not speak. NinjaOne posts
#: "Enterprise Solutions Engineer, Channel - French", which clears the priority
#: gate on "Solutions Engineer" and is still unapplicable.
REQUIRED_LANGUAGE = re.compile(
    r"\b(?:French|German|Japanese|Korean|Mandarin|Cantonese|Portuguese|Italian|"
    r"Dutch|Arabic|Hebrew|Polish|Turkish|Russian|Thai|Vietnamese|"
    r"Spanish[- ]speaking)\b(?!\s*(?:Guiana|Polynesia))",
    re.I,
)


# ── Discipline ────────────────────────────────────────────────────────────────

OFF_DISCIPLINE = re.compile(
    r"\bGIS\b|Marketing|\bSales\b|Finance|Accounting|Audit|Legal|\bHR\b|Recruit|"
    r"Supply Chain|Mechanical|Electrical|Optical|Chemical|Civil|Biolog|Clinical|"
    r"Nurse|Hardware|\bRTL\b|ASIC|VLSI|Silicon|Analog|\bPCB\b|Thermal|"
    r"Manufacturing|Test Bench|Device Engineer|\bCAE\b|Industrial|Actuar|"
    r"Insurance Analyst|Underwrit|\bMBA\b|Communications|Content|Graphic|"
    r"Drug|Genomic|Molecule|Pathology|Biologics|Veterinar|Consulting Intern|"
    r"Business Analyst|Economist|\bPolicy\b|Sustainab|Flood|Facilit|"
    r"Warehouse|Logistics|Procurement|Tax Intern|Treasury|Geothermal|"
    r"Failure Analysis|Metrology|Product Test|Validation Engineer|"
    r"\bServo\b|Test Engineer|Quality Engineer|Process Engineer|"
    r"Packaging|Structural|Propulsion|Avionics|Flight Test|Aerodynam",
    re.I,
)

SENIOR_TITLE = re.compile(
    r"\bSenior\b|\bStaff\b|\bPrincipal\b|\bLead\b|\bDirector\b|\bHead of\b|"
    r"\bManager\b|\bVP\b|\bSr\.?\b|\bII+\b|Founding",
    re.I,
)

# Checked before OFF_DISCIPLINE: these titles are wanted even when another word
# in them looks off-discipline.
PRIORITY_TITLE = re.compile(
    r"Forward[ -]?Deployed|\bFDE\b|\bFDSE\b|Deployment Strategist|"
    r"Deployment Engineer|Solutions Engineer|"
    r"Implementation Engineer|Customer Engineer|Field Engineer",
    re.I,
)

ON_DISCIPLINE = re.compile(
    r"Forward[ -]?Deployed|\bFDE\b|\bFDSE\b|Deployment Strategist|"
    r"Product Engineer|Solutions Engineer|Implementation Engineer|"
    r"Customer Engineer|Field Engineer|"
    r"Software|\bSDE\b|\bSWE\b|Engineer(?:ing)? Intern|Machine Learning|"
    r"\bML\b|AI Engineer|Artificial Intelligence|Backend|Back ?End|Full ?Stack|"
    r"Frontend|Front ?End|Platform|Infrastructure|Distributed|Systems|"
    r"Developer|Applied Scien|Agent|\bLLM\b|Research Engineer|Data Engineer|"
    r"Security Engineer|\bSRE\b|Cloud|DevOps|Mobile|iOS|Android|Web |"
    # Research and data-science titles. Left out at first, which dropped
    # "Research Scientist Intern" and "Data Science Intern" on a live run
    # while Scale AI's ML Research Intern sat on the apply list.
    r"Data Scien|Research Scien|Scientist|Middleware|Compiler|Computer Vision|"
    r"\bNLP\b|Deep Learning|Robotics|Quantum Comput",
    re.I,
)


def _all_locations_foreign(locations: list[str]) -> str:
    """Return the evidence string when every location is outside the US.

    Empty means keep the row. A row with no location at all is kept: a missing
    field is not an exclusion.
    """
    places = [loc.strip() for loc in locations if loc and loc.strip()]
    if not places:
        return ""
    for place in places:
        if _US_HINT.search(place) or not _NON_US.search(place):
            return ""
    return "; ".join(places)[:200]


def is_relevant(
    title: str,
    *,
    employer: str = "",
    locations: list[str] | None = None,
) -> RelevanceVerdict:
    """Decide whether *title* is worth reading the full posting for.

    Judged on the listing row only, so this costs nothing and runs before
    :func:`job_sentinel.core.eligibility.screen_url`.
    """
    name = (title or "").strip()

    # Before anything else, including priority titles: a clearance requirement
    # is not rescued by a good title.
    if hit := _DEFENSE.search((employer or "").strip()):
        return RelevanceVerdict(
            Relevance.OFF_TOPIC, "defense employer, needs a US clearance", hit.group(0)
        )

    if not name:
        return RelevanceVerdict(Relevance.RELEVANT)

    if hit := REQUIRED_LANGUAGE.search(name):
        return RelevanceVerdict(
            Relevance.OFF_TOPIC, "the role requires another language", hit.group(0)
        )

    priority = bool(PRIORITY_TITLE.search(name))

    if not priority and (hit := SENIOR_TITLE.search(name)):
        return RelevanceVerdict(Relevance.OFF_TOPIC, "not an early-career role", hit.group(0))

    if not priority and (hit := OFF_DISCIPLINE.search(name)):
        return RelevanceVerdict(Relevance.OFF_TOPIC, "off-discipline title", hit.group(0))

    if not priority and not ON_DISCIPLINE.search(name):
        return RelevanceVerdict(Relevance.OFF_TOPIC, "title is not software or AI", name[:120])

    if foreign := _all_locations_foreign(locations or []):
        return RelevanceVerdict(Relevance.OFF_TOPIC, "every location is outside the US", foreign)

    return RelevanceVerdict(Relevance.RELEVANT)
