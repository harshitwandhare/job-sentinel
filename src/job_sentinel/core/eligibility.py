"""
core/eligibility.py
───────────────────
Re-read a posting from the applicant-tracking system that actually serves it,
then decide whether the user can apply at all.

Aggregators and community lists carry eligibility flags that go stale in both
directions: roles marked sponsor-friendly that exclude sponsorship in the body
text, and roles marked closed that are still taking applications.  The only
trustworthy copy is the one the employer's own board returns, so every verdict
here quotes the sentence it was based on.

Rendered career pages are JavaScript, so each board is read through its JSON
API instead: Workday CXS, Greenhouse, Lever, Ashby, Workable, SmartRecruiters
and Oracle Recruiting.  Anything unrecognised falls back to stripped HTML.

Sponsorship policy and visa-class eligibility are different questions, and a
posting can be open on one while closed on the other.  An employer that
sponsors happily can still run a programme that excludes F-1 students outright,
which is why ``visa_class_excluded`` exists alongside ``no_sponsorship``.

A verdict is evidence, not a decision.  ``Verdict.blockers`` is what the user
reads before spending twenty minutes on a form; nothing here auto-rejects a
posting on the user's behalf.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

import httpx
from loguru import logger

__all__ = ["Rule", "Status", "Verdict", "screen_text", "screen_url"]

_UA = {"User-Agent": "job-sentinel/1.0 (+https://github.com/harshitwandhare/job-sentinel)"}


# ── Verdict model ─────────────────────────────────────────────────────────────


class Status(StrEnum):
    """How confident the screen is that the user may apply."""

    ELIGIBLE = "eligible"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Rule:
    """One named test over the posting text.

    Attributes
    ----------
    name:
        Short slug shown in the UI, e.g. ``"no_sponsorship"``.
    pattern:
        Compiled regex searched against each sentence of the posting.
    explain:
        Plain-English reason shown next to the quoted sentence.
    blocking:
        True when a match means the user cannot apply at all, False when it
        is a caution worth surfacing but not acting on.
    """

    name: str
    pattern: re.Pattern[str]
    explain: str
    blocking: bool = True


@dataclass
class Verdict:
    """Result of screening one posting."""

    status: Status
    blockers: list[tuple[str, str]] = field(default_factory=list)
    cautions: list[tuple[str, str]] = field(default_factory=list)
    title: str = ""
    source: str = ""
    detail: str = ""

    @property
    def summary(self) -> str:
        """One line for a table cell or a CLI row."""
        if self.status is Status.BLOCKED:
            return "; ".join(explain for explain, _ in self.blockers)
        if self.status is Status.UNKNOWN:
            return self.detail or "could not read the posting"
        return "; ".join(explain for explain, _ in self.cautions) or "no blockers found"


# ── Rules ─────────────────────────────────────────────────────────────────────


def _rule(name: str, pattern: str, explain: str, *, blocking: bool = True) -> Rule:
    return Rule(name, re.compile(pattern, re.I), explain, blocking)


#: A sponsorship denial that carries its own exception. Plenty of employers
#: write "we do not sponsor visas; however, candidates already authorised,
#: including F-1 students on CPT or OPT, are welcome" in a single sentence. The
#: denial matches, the exception is the part that decides it, and blocking on
#: the first half hides roles that are open. Checked against the sentence that
#: matched and the one after it, because the exception is often split off.
_SPONSORSHIP_EXCEPTION = re.compile(
    r"however[^.]{0,200}(?:\bF-?1\b|\bCPT\b|\bOPT\b|independently eligible"
    r"|already (?:authori[sz]ed|eligible))"
    r"|(?:\bF-?1\b|\bCPT\b|\bOPT\b)[^.]{0,120}"
    r"(?:are |is )?(?:eligible|welcome|accepted|may apply|qualify)"
    r"|candidates who are independently eligible",
    re.I,
)

#: Ordered so the most decisive reason is reported first.
DEFAULT_RULES: tuple[Rule, ...] = (
    _rule(
        "no_sponsorship",
        r"(will not|does not|do not|unable to|cannot)\s+"
        r"(provide|offer|sponsor|consider)[^.]{0,60}(sponsor|visa)"
        r"|without (requiring|the need for)[^.]{0,40}sponsorship"
        r"|not (require|requiring) sponsorship (now or )?in the future"
        r"|now and in the future"
        r"|authorized to work[^.]{0,60}(independently|without sponsorship)",
        "employer states it will not sponsor a visa",
    ),
    _rule(
        "visa_class_excluded",
        r"(individuals?|candidates?|applicants?|students?|employees?)[^.]{0,80}"
        r"(temporary )?visa (classification|status|categor)[^.]{0,160}not eligible"
        r"|\bF-?1\b[^.]{0,120}not eligible"
        r"|not eligible[^.]{0,120}\bF-?1\b"
        r"|(will not|do(es)? not) (hire|accept)[^.]{0,60}\b(cpt|opt)\b",
        "programme excludes F-1 students outright, whatever its sponsorship policy",
    ),
    _rule(
        "citizenship",
        r"must be a (u\.?s\.?|united states) citizen"
        r"|u\.?s\.? citizenship (is )?required"
        r"|citizens? only",
        "US citizenship required",
    ),
    _rule(
        "clearance",
        r"security clearance|secret clearance|top secret|polygraph|\bTS/SCI\b",
        "security clearance required",
    ),
    _rule(
        "export_control",
        r"export control|\bITAR\b|\bEAR\b\b|u\.?s\.? person",
        "subject to US export controls, which can stall an offer",
        blocking=False,
    ),
    _rule(
        "undergrad_only",
        r"enrollment in a 4-year undergraduate|undergraduate (students? )?only"
        r"|must be an undergraduate",
        "undergraduate-only programme",
    ),
    _rule(
        "phd_only",
        r"(ph\.?d\.?|doctoral)[^.]{0,40}(required|candidates only)"
        r"|must be (enrolled in|pursuing) a ph\.?d",
        "doctoral candidates only",
    ),
    _rule(
        "underclass_only",
        r"\b(sophomore|freshman|first-year)\b[^.]{0,40}(only|programme|program)"
        r"|rising sophomore",
        "aimed at first or second year students",
        blocking=False,
    ),
)

#: Degree-level exclusions that a title states on its own, for postings whose
#: body never repeats it. Deliberately not :data:`DEFAULT_RULES`: a title is a
#: few words with no context, and a false positive hides a role the user never
#: sees. Each rule needs an intern, co-op, programme or student role, and stands
#: down when the title also names another degree level.
TITLE_RULES: tuple[Rule, ...] = (
    _rule(
        "undergrad_only",
        r"^(?!.*(?<!under-)\b(?:(?:post-?)?grad(?:uate)?s?|master'?s?|m\.?s\b|mba|ph\.?d|doctoral)\b)"
        r"(?=.*\b(?:intern(?:ship)?s?|co-?op|program(?:me)?|students?)\b)"
        r".*\bunder-?grad(?:uate)?s?\b",
        "undergraduate-only programme",
    ),
    _rule(
        "phd_only",
        r"^(?!.*\b(?:bachelor'?s?|master'?s?|b\.?s\b|m\.?s\b|mba|(?:under-?)?grad(?:uate)?s?)\b)"
        r"(?=.*\b(?:intern(?:ship)?s?|co-?op)\b)"
        r".*\b(?:ph\.?d|doctoral)",
        "doctoral candidates only",
    ),
)


# ── Board resolution ──────────────────────────────────────────────────────────


def _workday(host: str, path: str) -> str:
    parts = [p for p in path.split("/") if p and p != "en-US"]
    # Same suffix rule as the resolver: a bare endswith would also accept
    # "notmyworkdaysite.com" and pick the wrong path layout.
    if _hosted_at(host, "myworkdaysite.com"):  # /recruiting/<tenant>/<site>/job/...
        tenant, site, rest = parts[1], parts[2], "/".join(parts[3:])
    else:
        tenant, site, rest = host.split(".")[0], parts[0], "/".join(parts[1:])
    return f"https://{host}/wday/cxs/{tenant}/{site}/{rest}"


#: One row per board: host marker, path pattern, kind, and a template whose
#: ``{g1}``/``{g2}`` placeholders take the pattern's capture groups.
_BOARDS: tuple[tuple[str, str, str, str], ...] = (
    (
        "greenhouse.io",
        r"/([^/]+)/jobs/(\d+)",
        "greenhouse",
        "https://boards-api.greenhouse.io/v1/boards/{g1}/jobs/{g2}",
    ),
    (
        "lever.co",
        r"/([^/]+)/([0-9a-f-]{36})",
        "lever",
        "https://api.lever.co/v0/postings/{g1}/{g2}",
    ),
    (
        "ashbyhq.com",
        r"/([^/]+)/([0-9a-f-]{36})",
        "ashby",
        "https://api.ashbyhq.com/posting-api/job-board/{g1}",
    ),
    (
        "smartrecruiters.com",
        r"/([^/]+)/(\d+)",
        "smartrecruiters",
        "https://api.smartrecruiters.com/v1/companies/{g1}/postings/{g2}",
    ),
    (
        "oraclecloud.com",
        r"/job/(\d+)",
        "oracle",
        "https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
        '?finder=ById;Id="{g1}"&expand=all',
    ),
    (
        "eightfold.ai",
        r"/careers/job/(\d+)",
        "eightfold",
        "https://{host}/api/apply/v2/jobs/{g1}?domain={host}",
    ),
    (
        "icims.com",
        r"/jobs/(\d+)",
        "icims",
        "https://{host}/jobs/{g1}/job?in_iframe=1",
    ),
)


def _hosted_at(host: str, domain: str) -> bool:
    """True when *host* is *domain* itself or a subdomain of it.

    A substring test is unsafe: "greenhouse.io" sits inside
    "greenhouse.io.example.net" and "notgreenhouse.io" alike. That matters
    because a posting URL arrives from a community-maintained list anyone can
    open a pull request against, and the Workday and Oracle templates build
    their request URL out of the host they were handed. Matching on the
    registrable suffix keeps a lookalike host from steering a fetch.
    """
    return host == domain or host.endswith(f".{domain}")


def _resolve(url: str) -> tuple[str, str, str] | None:
    """Return (api_url, board_kind, hint) for *url*, or None when unrecognised.

    *hint* identifies which posting to pick out of a response that carries more
    than one. Ashby has no per-posting endpoint, so its template fetches the
    whole board and the hint is the posting's own id. Without it ``_unpack``
    would read whichever job the board happens to list first, and screen a
    posting the caller never asked about.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return None
    # hostname, not netloc: it is lower-cased and carries no port or userinfo,
    # so "user@evil.net" and ":8080" cannot smuggle a match past the check.
    host, path = (parsed.hostname or ""), parsed.path

    if _hosted_at(host, "myworkdayjobs.com") or _hosted_at(host, "myworkdaysite.com"):
        return _workday(host, path), "workday", ""

    for marker, pattern, kind, template in _BOARDS:
        if not _hosted_at(host, marker):
            continue
        match = re.search(pattern, path)
        if match:
            groups = match.groups()
            slots = {f"g{i}": g for i, g in enumerate(groups, start=1)}
            hint = groups[1] if kind == "ashby" and len(groups) > 1 else ""
            return template.format(host=host, **slots), kind, hint
    return None


def _strip(markup: str) -> str:
    """Flatten markup to text.

    Entities are resolved *before* tags are removed: Greenhouse and several
    other boards return HTML that is itself entity-escaped inside the JSON, so
    stripping first would leave ``&lt;p class=...&gt;`` sitting in the output
    and a quoted blocker would be unreadable.
    """
    markup = html.unescape(markup)
    markup = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", markup, flags=re.S | re.I)
    markup = re.sub(r"</(p|div|li|br|tr|h\d)>", "\n", markup, flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", " ", markup))


def _unpack(kind: str, body: str, hint: str = "") -> tuple[str, str]:
    """Return (title, description_text) for a board response.

    *hint* picks one posting out of a multi-posting response. See ``_resolve``.
    """
    if kind in ("raw", "icims"):
        return "", _strip(body)

    data: Any = json.loads(body)
    if kind == "workday":
        info = data.get("jobPostingInfo", {})
        return info.get("title", ""), _strip(info.get("jobDescription", ""))
    if kind == "greenhouse":
        return data.get("title", ""), _strip(data.get("content", ""))
    if kind == "lever":
        parts = [data.get("descriptionPlain", "")]
        parts += [f"{s.get('text', '')} {s.get('content', '')}" for s in data.get("lists", [])]
        return data.get("text", ""), _strip(" ".join(parts))
    if kind == "smartrecruiters":
        sections = data.get("jobAd", {}).get("sections", {})
        text = " ".join(str(v.get("text", "")) for v in sections.values() if isinstance(v, dict))
        return data.get("name", ""), _strip(text)
    if kind == "oracle":
        items = data.get("items") or [{}]
        item = items[0]
        return item.get("Title", ""), _strip(item.get("ExternalDescriptionStr", ""))
    if kind == "eightfold":
        job = data.get("job") if isinstance(data.get("job"), dict) else data
        return job.get("name", "") or job.get("title", ""), _strip(job.get("job_description", ""))
    if kind == "ashby":
        jobs = data.get("jobs", [])
        # The board carries every open role, so take the one the URL named.
        # Falling back to the first would screen an unrelated posting and
        # report its blockers as if they were this one's.
        match = next((j for j in jobs if j.get("id") == hint), None) if hint else None
        if match is None:
            if hint:
                raise KeyError(f"ashby posting {hint} not on this board")
            match = jobs[0] if jobs else {}
        return match.get("title", ""), _strip(match.get("descriptionHtml", ""))
    return "", _strip(body)


# ── Screening ─────────────────────────────────────────────────────────────────

_SENTENCE = re.compile(r"[^.!?\n]{10,400}[.!?\n]")

#: Abbreviations whose full stop does not end a sentence. Splitting on them
#: cuts a requirement in half and the rule then matches neither piece:
#: "Must be legally authorized to work in the U.S. without sponsorship"
#: became "…work in the U.S." and "without sponsorship.", so a posting that
#: plainly rules the applicant out screened as eligible.
_ABBREVIATIONS = (
    "u.s.a.",
    "u.s.",
    "u.k.",
    "e.g.",
    "i.e.",
    "etc.",
    "inc.",
    "ltd.",
    "corp.",
    "co.",
    "vs.",
    "approx.",
    "ph.d.",
    "b.s.",
    "m.s.",
    "b.a.",
    "m.a.",
    "a.m.",
    "p.m.",
    "dr.",
    "mr.",
    "mrs.",
    "ms.",
    "st.",
    "no.",
)
#: Longest first, so "u.s.a." is masked before "u.s." can match inside it.
_ABBREV_RE = re.compile(
    "|".join(re.escape(a) for a in sorted(_ABBREVIATIONS, key=len, reverse=True)),
    re.I,
)
#: A single initial, as in "J. Smith" or a lettered clause.
_INITIAL_RE = re.compile(r"\b([A-Z])\.")
_DOT = "\x00"


def split_sentences(text: str) -> list[str]:
    """Split *text* into sentences without breaking on abbreviations.

    The full stops inside known abbreviations and single initials are masked
    before splitting and restored afterwards, so a sentence survives whole and
    a rule sees the whole requirement.
    """
    return [s.replace(_DOT, ".") for s in _split_masked(text)]


def _split_masked(text: str) -> list[str]:
    """Split, leaving abbreviation stops masked. Used by both helpers."""
    masked = _ABBREV_RE.sub(lambda m: m.group(0).replace(".", _DOT), text)
    masked = _INITIAL_RE.sub(lambda m: f"{m.group(1)}{_DOT}", masked)
    return [s.strip() for s in _SENTENCE.findall(masked)]


def _for_matching(masked_sentence: str) -> str:
    """Drop the masked stops so a rule's ``[^.]`` span can cross them.

    Rules bound their spans with ``[^.]`` to stay inside one sentence. That
    also stops them crossing the dots in "U.S.", so "authorized to work in the
    U.S. without sponsorship" matched no rule at all. Matching against "U S"
    keeps the span working; the quote shown to the user is the real sentence.
    """
    return masked_sentence.replace(_DOT, " ")


def screen_text(text: str, rules: tuple[Rule, ...] = DEFAULT_RULES) -> Verdict:
    """Screen posting *text* against *rules*, quoting the sentence that matched.

    Parameters
    ----------
    text:
        The posting body as plain text.
    rules:
        Tests to apply; defaults to :data:`DEFAULT_RULES`.

    Returns
    -------
    Verdict
        ``UNKNOWN`` when *text* is too short to judge, otherwise ``BLOCKED``
        if any blocking rule matched and ``ELIGIBLE`` if none did.
    """
    if len(text.strip()) < 200:
        return Verdict(Status.UNKNOWN, detail="posting text too short to screen")

    masked = _split_masked(text)
    sentences = [m.replace(_DOT, ".") for m in masked]
    probes = [_for_matching(m) for m in masked]
    verdict = Verdict(Status.ELIGIBLE)
    for rule in rules:
        for index, sentence in enumerate(sentences):
            if not rule.pattern.search(probes[index]):
                continue
            if rule.name == "no_sponsorship":
                window = " ".join(probes[index : index + 2])
                if _SPONSORSHIP_EXCEPTION.search(window):
                    verdict.cautions.append(
                        (
                            "sponsorship is excluded but the posting names an exception "
                            "for candidates already authorised, so read it before skipping",
                            re.sub(r"\s+", " ", window)[:300],
                        )
                    )
                    break
            quote = re.sub(r"\s+", " ", sentence)[:300]
            target = verdict.blockers if rule.blocking else verdict.cautions
            target.append((rule.explain, quote))
            break

    if verdict.blockers:
        verdict.status = Status.BLOCKED
    return verdict


#: Where a posting states the graduation window it will accept.
_GRADUATION_ANCHOR = re.compile(
    r"graduat\w*|degree conferral|conferral date|complet\w+ (?:your |their )?degree",
    re.I,
)
_YEAR = re.compile(r"\b(20[2-3]\d)\b")
#: "December 2027 or later" has no upper bound, so a later conferral still fits.
_OPEN_ENDED = re.compile(r"or (?:later|after|beyond)|onwards?|and beyond", re.I)
#: A posting that wants the student back in class afterwards states no year.
_RETURNING = re.compile(
    r"return(?:ing)? to (?:school|your degree|a degree|university|studies)"
    r"|must be enrolled[^.]{0,60}(?:following|after) the internship"
    r"|continuing (?:your )?(?:studies|education) after",
    re.I,
)


def graduation_window(text: str) -> tuple[set[int], bool]:
    """Return the graduation years *text* names, and whether it is open-ended.

    Postings write the window as a range: "Fall/Winter 2027 or Spring/Summer
    2028", "December 2027 through June 2028". Reading only the first year a
    clause contains rules out candidates the posting actually wants, so every
    year in the clause is collected.

    An empty set means the posting never states a window, which is not the
    same as stating one the reader misses.
    """
    years: set[int] = set()
    open_ended = False
    for match in _GRADUATION_ANCHOR.finditer(text):
        clause = text[match.start() : match.end() + 200]
        found = {int(y) for y in _YEAR.findall(clause)}
        if found:
            years |= found
            open_ended = open_ended or bool(_OPEN_ENDED.search(clause))
    return years, open_ended


def graduation_excluded(text: str, grad_year: int) -> bool:
    """True when *text* names a graduation window that *grad_year* misses.

    False whenever the posting is silent, open-ended, or asks for someone
    returning to study, because none of those rule the candidate out.
    """
    years, open_ended = graduation_window(text)
    if not years or grad_year in years or _RETURNING.search(text):
        return False
    if open_ended and grad_year >= max(years):
        return False
    return max(years) < grad_year


def _screen_title(verdict: Verdict, *titles: str) -> None:
    """Add to *verdict* any blocker that the posting's titles state themselves.

    The titles are judged together, so another degree level named in either one
    is enough to hold a rule back.
    """
    combined = " | ".join(dict.fromkeys(t.strip() for t in titles if t.strip()))
    reported = {explain for explain, _ in verdict.blockers}
    for rule in TITLE_RULES:
        if rule.explain not in reported and rule.pattern.search(combined):
            verdict.blockers.append((rule.explain, combined[:300]))
            verdict.status = Status.BLOCKED


def screen_url(url: str, *, title: str = "", timeout: float = 30.0) -> Verdict:
    """Fetch *url* through its own board API and screen the result.

    *title* is the one the posting was listed under. It is screened along with
    the board's own title, which unrecognised hosts do not provide.

    Never raises: a transport error or an unreadable board becomes an
    ``UNKNOWN`` verdict carrying the reason in ``detail``, unless a title
    already rules the user out.
    """
    resolved = _resolve(url)
    api_url, kind, hint = resolved if resolved else (url, "raw", "")
    headers = dict(_UA)
    if kind == "oracle":
        headers["REST-Framework-Version"] = "4"

    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
            body = client.get(api_url).raise_for_status().text
        board_title, text = _unpack(kind, body, hint)
    except (httpx.HTTPError, json.JSONDecodeError, KeyError, IndexError) as exc:
        logger.debug("eligibility: {} unreadable via {}: {}", url, kind, exc)
        verdict = Verdict(Status.UNKNOWN, source=kind, detail=f"{type(exc).__name__}: {exc}")
    else:
        verdict = screen_text(text)
        verdict.title, verdict.source = board_title, kind

    _screen_title(verdict, verdict.title, title)
    return verdict
