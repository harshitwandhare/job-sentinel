"""
api/app.py
───────────
A thin, local FastAPI layer over the existing typed core. The web UI is just a
surface over this — there is **no business logic here**, only HTTP plumbing that
calls the same profile/repository/tailor code the CLI uses. That keeps a single
source of truth and means the UI can never drift from the engine.

Run it:
    uv run uvicorn job_sentinel.api.app:app --reload      # or: job-sentinel serve

Local-first: it binds to localhost and only allows local origins, so nothing is
exposed off the machine. ``create_app`` takes optional profile/DB paths so tests
never touch the user's real ``data/`` files.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from importlib.metadata import version as package_version
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field

from job_sentinel.api.chat import ChatMessage, ChatReply
from job_sentinel.api.chat import answer as chat_answer
from job_sentinel.api.ops import OpsConfigError, OpsConflictError, get_runner
from job_sentinel.core.models import (
    Application,
    ApplicationStage,
    ApplicationStatus,
    DocumentKind,
    GeneratedDocument,
    JobPosting,
)
from job_sentinel.core.receipts import (
    DEFAULT_RECEIPTS_PATH,
    load_receipts,
    mark_submitted,
    record_receipt,
    save_receipts,
    summarise,
)
from job_sentinel.documents.match import MatchResult, match_profile_to_job
from job_sentinel.documents.tailor import KeywordTailor, TailorResult
from job_sentinel.profile import (
    DEFAULT_ANSWERS_PATH,
    DEFAULT_FIELDMAP_PATH,
    DEFAULT_GAPS_PATH,
    DEFAULT_PROFILE_PATH,
    AnswerBank,
    FieldKind,
    FieldMap,
    LearnedLabel,
    Profile,
    is_date_part,
    load_answers,
    load_fieldmap,
    load_gaps,
    load_profile,
    record_gaps,
    save_fieldmap,
    save_gaps,
    save_profile,
)

if TYPE_CHECKING:
    from job_sentinel.core.runner import ApplyRunner
    from job_sentinel.documents.llm import OllamaClient
    from job_sentinel.documents.tailor import Tailor

# data/ lives at the repo root (src/job_sentinel/api/app.py -> parents[3]).
_DATA_DIR = Path(__file__).resolve().parents[3] / "data"

# The filler scripts, served so a Claude session can inject them into a
# page by URL instead of pasting them. Absent from a wheel install, which
# ships src/ only, so the route degrades to a 404 with an explanation.
_FILL_DIR = Path(__file__).resolve().parents[3] / "extension" / "fill"

#: The filler scripts are the repository's own code and carry no user data,
#: so they are readable from any origin. That matters because a board with a
#: strict script-src (Greenhouse has one) blocks a script tag pointing at
#: localhost, leaving fetch-and-evaluate as the only way in. Nothing under
#: /api is opened up by this.
_PUBLIC_SCRIPT_HEADERS = {"Access-Control-Allow-Origin": "*"}

#: Lines that are nothing but a comment. Line-based on purpose: a real
#: minifier would have to parse regex literals and template strings to
#: avoid corrupting them, and the filler scripts are read by users.
_COMMENT_LINE = re.compile(r"^\s*(//|/\*|\*/|\*(?!/))")


def _strip_comment_lines(text: str) -> str:
    """Drop comment-only lines and indentation from a filler script."""
    kept = [
        line.strip() for line in text.splitlines() if line.strip() and not _COMMENT_LINE.match(line)
    ]
    return "\n".join(kept)


# The local Next.js dev server (and a future packaged UI) call this API.
# Next picks the next free port when 3000 is taken, so accept any localhost
# port rather than a fixed list — the API still only binds to 127.0.0.1.
# Extension origins are also allowed so the browser extension can POST
# directly to the local API without a CORS preflight failure.
_LOCAL_ORIGIN_REGEX = (
    r"https?://(localhost|127\.0\.0\.1)(:\d+)?"
    r"|chrome-extension://[a-p]{32}"
    r"|moz-extension://[0-9a-f-]+"
)


class HealthResponse(BaseModel):
    status: str = "ok"
    service: str = "job-sentinel-api"


class AuthLoginRequest(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)


class AuthCreateUserRequest(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=8, description="At least 8 characters")
    is_admin: bool = False


class ProfileSummary(BaseModel):
    name: str
    education: int
    experience: int
    projects: int
    skills: int
    certifications: int
    awards: int
    publications: int


class TailorRequest(BaseModel):
    job_description: str = Field(min_length=1, description="The job text to tailor toward")


class MatchRequest(BaseModel):
    job_description: str | None = Field(default=None, description="Raw job-description text")
    posting_id: str | None = Field(default=None, description="ID of a stored JobPosting to match")
    ai: bool = Field(default=True, description="Generate an AI-grounded rationale (if available)")


class BuildRequest(BaseModel):
    job_description: str = Field(default="", description="Optional JD to tailor toward")
    ai: bool = Field(default=False, description="Use the local LLM to rephrase (if available)")


class StatusRequest(BaseModel):
    status: ApplicationStatus


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=40)


class LoginRequest(BaseModel):
    timeout: int = Field(default=300, ge=30, le=900, description="Seconds to wait for sign-in")


class ScrapeRequest(BaseModel):
    send: bool = Field(default=False, description="Send alerts (default: dry run)")


class CoverRequest(BaseModel):
    job_description: str = Field(default="", description="Optional JD to target")
    role: str = Field(default="", description="Role title for the opening line")
    company: str = Field(default="", description="Company / department name")
    ai: bool = Field(default=False, description="Polish with the local LLM (if available)")


class InterviewQuestionsRequest(BaseModel):
    job_description: str = Field(default="", description="Job description text to tailor questions")
    role: str = Field(default="", description="Role title (used when no JD is supplied)")
    count: int = Field(default=10, ge=1, le=30, description="Number of questions to generate")
    ai: bool = Field(default=True, description="Use local LLM when available")


class InterviewQuestion(BaseModel):
    category: str  # e.g. "Behavioural", "Technical", "Role-specific", "Culture fit"
    question: str


class InterviewQuestionsResponse(BaseModel):
    questions: list[InterviewQuestion]
    source: str  # "llm" | "deterministic"
    role_hint: str  # the role / JD title we detected


class _SourceConfigKeys(BaseModel):
    ADZUNA_APP_ID: str | None = None
    ADZUNA_APP_KEY: str | None = None
    ADZUNA_COUNTRY: str | None = None
    USAJOBS_API_KEY: str | None = None
    USAJOBS_EMAIL: str | None = None
    THEMUSE_API_KEY: str | None = None


class AnswerMatchRequest(BaseModel):
    """Form labels scraped from one page, in document order.

    ``ats`` scopes the learned field map: a wording taught for Workday
    should not answer a differently-meant question on Greenhouse.
    """

    labels: list[str] = Field(default_factory=list)
    ats: str = "any"


class ObservedGap(BaseModel):
    """A question a form asked that the bank had no field for.

    There is deliberately no ``value`` here. The capture path records the
    question, never an answer, so nothing a page sends can end up stored as
    the applicant's own answer.
    """

    label: str
    kind: str = "text"
    options: list[str] = Field(default_factory=list)
    ats: str = "any"
    url: str = ""


class GapReport(BaseModel):
    """Everything one filling pass could not answer."""

    gaps: list[ObservedGap] = Field(default_factory=list)


class ObservedField(BaseModel):
    """One field as a filling pass left it.

    Unlike :class:`ObservedGap` this does carry a value, because a receipt
    that cannot say what was sent answers nothing. ``private`` asks for the
    value to be stored redacted, so a GPA or an address is not copied into a
    second file on its way to being proof the question was answered.
    """

    label: str
    outcome: str = "needs_you"
    value: str = ""
    reason: str = ""
    kind: str = "text"
    private: bool = False


class RunPosting(BaseModel):
    """One posting to open in the headed run."""

    url: str
    title: str = ""
    company: str = ""


class RunStartRequest(BaseModel):
    """Start, or add to, a headed filling run."""

    #: How many queued postings to take when none are named.
    limit: int = 25
    #: Tabs open at once. Each is a live page, so this is not a throughput dial.
    concurrency: int = 5
    #: Named postings instead of the tracker's queue.
    postings: list[RunPosting] = Field(default_factory=list)


class RunAnswerRequest(BaseModel):
    """An answer to a question that stopped a tab."""

    label: str
    value: str
    kind: str = "text"
    #: Store it in the bank so no later form asks again. The default, since
    #: that is the whole reason a tab stops rather than skipping the field.
    remember: bool = True
    #: An empty value records that this question is deliberately left to the
    #: applicant. The note says why, and the overlay shows it.
    note: str = ""


class ReceiptReport(BaseModel):
    """What one filling pass did to one posting."""

    url: str
    title: str = ""
    company: str = ""
    ats: str = ""
    resume: str = ""
    resume_reason: str = ""
    fields: list[ObservedField] = Field(default_factory=list)


class AnswerMatch(BaseModel):
    """One label resolved against the answer bank.

    ``field_id`` is null when nothing matched, and ``value`` is null for a
    private field, so the caller can tell "we have no answer" apart from "the
    user must answer this themselves".
    """

    label: str
    field_id: str | None = None
    kind: str | None = None
    value: str | None = None
    options: list[str] = Field(default_factory=list)
    private: bool = False
    note: str = ""
    learned: bool = False


class LearnLabelRequest(BaseModel):
    """Teach the filler that a form wording means a stored answer."""

    label: str
    field_id: str
    ats: str = "any"


class SourceConfigRequest(BaseModel):
    enabled_sources: list[str] | None = None
    keys: _SourceConfigKeys | None = None


class SourceSearchRequest(BaseModel):
    keywords: str = ""
    location: str = ""
    remote: bool | None = None
    job_type: str = ""
    salary_min: int | None = None
    date_posted_days: int | None = None
    radius_km: int | None = None
    seniority: str = ""
    company: str = ""
    limit: int = Field(default=50, ge=1)
    sources: list[str] | None = None  # restrict to specific source IDs


class ApplyFindRequest(SourceSearchRequest):
    """A search, plus what to do with what it finds.

    ``screen`` re-reads each posting through its own board, which is the slow
    part of a run and the part that keeps blocked roles out of the queue.
    """

    screen: bool = True
    timeout: float = Field(default=30.0, gt=0)


class CompanyBoardRequest(BaseModel):
    ats: str
    slug: str


class ApplicationCreateRequest(BaseModel):
    # From a tracked posting — if provided, fields are copied from it.
    posting_id: str | None = Field(default=None)
    # Manual fields (also used when overriding posting-sourced values).
    title: str = Field(default="")
    employer: str = Field(default="")
    location: str = Field(default="")
    url: str = Field(default="")
    source: str = Field(default="")
    stage: ApplicationStage = Field(default=ApplicationStage.SAVED)
    salary: str = Field(default="")
    applied_date: str = Field(default="")
    deadline: str = Field(default="")
    notes: str = Field(default="")
    resume_document_id: str | None = Field(default=None)


class ApplicationPatchRequest(BaseModel):
    stage: ApplicationStage | None = Field(default=None)
    notes: str | None = Field(default=None)
    applied_date: str | None = Field(default=None)
    deadline: str | None = Field(default=None)
    salary: str | None = Field(default=None)
    resume_document_id: str | None = Field(default=None)
    title: str | None = Field(default=None)
    employer: str | None = Field(default=None)
    location: str | None = Field(default=None)
    url: str | None = Field(default=None)
    source: str | None = Field(default=None)


# Request models stay at module level. With postponed annotations FastAPI cannot
# resolve a class local to create_app, and silently reads the body as a query
# parameter instead.
class _LLMSideInput(BaseModel):
    provider: str = ""
    model: str = ""
    base_url: str | None = None  # None = leave unchanged; "" = clear
    api_key: str | None = None  # None = leave unchanged; "" = clear


class LLMConfigPutRequest(BaseModel):
    chat: _LLMSideInput = _LLMSideInput()
    embed: _LLMSideInput = _LLMSideInput()


class LLMTestRequest(BaseModel):
    target: str  # "chat" | "embed"


def _summary(p: Profile) -> ProfileSummary:
    return ProfileSummary(
        name=p.basics.name,
        education=len(p.education),
        experience=len(p.experience),
        projects=len(p.projects),
        skills=len(p.skills),
        certifications=len(p.certifications),
        awards=len(p.awards),
        publications=len(p.publications),
    )


def create_app(
    profile_path: Path | None = None,
    db_path: Path | None = None,
    auth_dir: Path | None = None,
    answers_path: Path | None = None,
    fieldmap_path: Path | None = None,
    gaps_path: Path | None = None,
    receipts_path: Path | None = None,
) -> FastAPI:
    """Build the FastAPI app. Paths are injectable so tests stay isolated."""
    profile_path = profile_path or DEFAULT_PROFILE_PATH
    answers_path = answers_path or DEFAULT_ANSWERS_PATH
    fieldmap_path = fieldmap_path or DEFAULT_FIELDMAP_PATH
    gaps_path = gaps_path or DEFAULT_GAPS_PATH
    receipts_path = receipts_path or DEFAULT_RECEIPTS_PATH
    db_path = db_path or (_DATA_DIR / "jobs.db")
    auth_dir = auth_dir or _DATA_DIR

    app = FastAPI(
        title="Job Sentinel API",
        version=package_version("job-sentinel"),
        summary="Local API over the job-sentinel core (profile, jobs, résumé tailoring).",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=_LOCAL_ORIGIN_REGEX,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # ── Authentication (AUTH_MODE: off | demo | required) ─────────────────
    import os

    from job_sentinel.api.auth import AuthError, TokenIssuer, User, UserStore

    auth_mode = os.environ.get("AUTH_MODE", "off").strip().lower()
    if auth_mode not in ("off", "demo", "required"):
        auth_mode = "off"
    user_store = UserStore(auth_dir / "users.json")
    token_issuer = TokenIssuer(auth_dir / "auth_secret")

    def _bearer_user(request: Request) -> User | None:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return None
        try:
            return token_issuer.verify(header[7:].strip())
        except AuthError:
            return None

    # Paths that never need a token (health, docs, and the auth flow itself).
    _public_paths = ("/health", "/docs", "/openapi.json", "/api/auth/")

    @app.middleware("http")
    async def auth_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        """demo: writes need a login · required: everything needs a login."""
        path = request.url.path
        if (
            auth_mode == "off"
            or request.method == "OPTIONS"
            or any(path.startswith(p) for p in _public_paths)
            or (auth_mode == "demo" and request.method in ("GET", "HEAD"))
        ):
            return await call_next(request)
        user = _bearer_user(request)
        if user is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "Login required — POST /api/auth/login for a token."},
            )
        request.state.user = user
        return await call_next(request)

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        user = _bearer_user(request)
        return {
            "mode": auth_mode,
            "users_exist": user_store.has_users(),
            "user": user.model_dump() if user else None,
        }

    @app.post("/api/auth/login")
    def auth_login(req: AuthLoginRequest) -> dict[str, Any]:
        try:
            user = user_store.authenticate(req.username, req.password)
        except AuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        return {"token": token_issuer.issue(user), "user": user.model_dump()}

    @app.post("/api/auth/users")
    def auth_create_user(req: AuthCreateUserRequest, request: Request) -> dict[str, Any]:
        """Admin-only: create an account (how you invite someone to your instance)."""
        actor = _bearer_user(request)
        if user_store.has_users() and (actor is None or not actor.is_admin):
            raise HTTPException(status_code=403, detail="Only an admin can create accounts.")
        try:
            user = user_store.add_user(
                req.username,
                req.password,
                is_admin=req.is_admin if user_store.has_users() else True,
            )
        except AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"user": user.model_dump()}

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse()

    @app.get("/api/profile", response_model=Profile)
    def get_profile() -> Profile:
        return load_profile(profile_path)

    @app.put("/api/profile", response_model=Profile)
    def put_profile(profile: Profile) -> Profile:
        """Replace the stored profile (validated by pydantic) and persist it."""
        save_profile(profile, profile_path)
        return profile

    @app.post("/api/profile/import-resume", response_model=Profile)
    async def import_resume(file: UploadFile, ai: bool = True) -> Profile:
        """
        Parse an uploaded resume PDF into a Profile **draft**.

        Nothing is saved — the UI loads the result into the editor so the
        user reviews and saves explicitly. ``ai=true`` (default) uses the
        local LLM when available; otherwise the heuristic parser runs.
        """
        from job_sentinel.documents.resume_import import (
            ResumeImportError,
            extract_pdf_text,
            parse_resume_text,
        )

        if file.content_type not in ("application/pdf", "application/octet-stream", None):
            raise HTTPException(status_code=415, detail="Upload a PDF file.")
        data = await file.read()
        if len(data) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="PDF is larger than 10 MB.")
        try:
            text = extract_pdf_text(data)
        except ResumeImportError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        client = _resolve_ollama() if ai else None
        return parse_resume_text(text, client=client)

    @app.get("/api/profile/summary", response_model=ProfileSummary)
    def profile_summary() -> ProfileSummary:
        return _summary(load_profile(profile_path))

    @app.get("/fill/bundle.js", response_class=PlainTextResponse)
    def fill_bundle(response: Response, min: bool = False, only: str = "") -> str:
        """Every filler script concatenated, for pages a script tag cannot reach.

        Most boards load ``/fill/<file>`` by script tag happily. Greenhouse and
        a few others ship a Content-Security-Policy that blocks any script src
        they did not list, so there the session pastes this bundle into one
        evaluation instead, which CSP does not govern.

        ``min=1`` strips comment lines and indentation, which roughly thirds
        the size. It is deliberately line-based rather than a real minifier:
        nothing is renamed, so what runs is still the code in the repository.
        """
        adapters = ["workday", "greenhouse", "lever", "ashby"]
        wanted = [a.strip() for a in only.split(",") if a.strip()]
        if wanted:
            # The session knows the host before it loads anything, and most
            # boards block loading by URL, so the bundle gets pasted. Sending
            # one adapter instead of five is the difference between 8KB and
            # 22KB of paste. Unknown names are ignored rather than refused:
            # the generic adapter still answers.
            adapters = [a for a in adapters if a in wanted]
        parts = [
            "dom.js",
            "registry.js",
            *[f"adapters/{a}.js" for a in adapters],
            "adapters/generic.js",
            "claude.js",
        ]
        response.headers.update(_PUBLIC_SCRIPT_HEADERS)
        chunks: list[str] = []
        for part in parts:
            path = _FILL_DIR / part
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            if min:
                text = _strip_comment_lines(text)
            chunks.append(text)
        if not chunks:
            raise HTTPException(
                status_code=404,
                detail="extension/fill is missing; the scripts ship with the repository",
            )
        return "\n".join(chunks)

    @app.get("/fill/{name:path}", response_class=FileResponse)
    def fill_script(name: str) -> FileResponse:
        """Serve one of the browser-filler scripts to an injecting session.

        A page on an employer's domain cannot read the answer bank: CORS only
        allows local origins. It can load these scripts, because a script tag
        is not a cross-origin read. The values still come from Claude, which
        calls the API itself.
        """
        media = {".js": "text/javascript", ".html": "text/html"}.get(Path(name).suffix)
        if media is None:
            raise HTTPException(status_code=404, detail="not a filler script")
        target = (_FILL_DIR / name).resolve()
        if not target.is_relative_to(_FILL_DIR.resolve()) or not target.is_file():
            raise HTTPException(
                status_code=404,
                detail=(
                    f"{name} is not in extension/fill. The filler scripts ship with the "
                    "repository, not with the installed package."
                ),
            )
        return FileResponse(target, media_type=media, headers=_PUBLIC_SCRIPT_HEADERS)

    @app.get("/api/answers", response_model=AnswerBank)
    def get_answers() -> AnswerBank:
        """The stored answer bank, as the browser filler consumes it."""
        return load_answers(answers_path)

    @app.post("/api/answers/match", response_model=list[AnswerMatch])
    def match_answers(req: AnswerMatchRequest) -> list[AnswerMatch]:
        """Resolve form labels to stored answers, in the order they were sent.

        One request per page rather than one per field, so the filler makes a
        single round trip. A label with no stored answer still comes back, with
        ``field_id`` null, so the overlay can show the user what it skipped.
        """
        bank = load_answers(answers_path)
        learned_map = load_fieldmap(fieldmap_path)
        by_id = {f.id: f for f in bank.fields}
        out: list[AnswerMatch] = []
        touched = False

        for label in req.labels:
            field = bank.find(label)
            learned = False
            if field is None:
                # Nothing in the bank words it this way. Fall back to whatever
                # the user taught the filler the last time a form asked.
                field_id = learned_map.resolve(label, req.ats)
                field = by_id.get(field_id or "")
                if field is not None:
                    learned = True
                    learned_map.record_use(label, req.ats)
                    touched = True
            if (
                field is not None
                and learned
                and is_date_part(label)
                and field.kind is FieldKind.DATE
            ):
                # The bank already refuses this pairing. A wording taught on
                # some earlier form must not be able to reintroduce it and put
                # a whole date into a month dropdown.
                field = None
            if field is None:
                out.append(AnswerMatch(label=label))
                continue
            private = bank.is_private(field.id)
            out.append(
                AnswerMatch(
                    label=label,
                    field_id=field.id,
                    kind=field.kind,
                    # A private field is never handed out, even when a value
                    # somehow reached the file: the user answers it in person.
                    value=None if private else field.value,
                    options=field.options,
                    private=private,
                    note=field.note,
                    learned=learned,
                )
            )

        if touched:
            save_fieldmap(learned_map, fieldmap_path)
        return out

    @app.post("/api/answers/gaps")
    def record_answer_gaps(req: GapReport) -> dict[str, Any]:
        """Record the questions a form asked that nothing in the bank answers.

        Called once per filling pass rather than once per field. Writes only
        the question: there is no path from here to a stored answer, which is
        why a page being able to reach this endpoint is harmless.
        """
        log, added, bumped = record_gaps([g.model_dump() for g in req.gaps], path=gaps_path)
        if added or bumped:
            save_gaps(log, gaps_path)
        return {"added": added, "already_known": bumped, "total": len(log.gaps)}

    @app.get("/api/answers/gaps")
    def list_answer_gaps(limit: int = 100) -> list[dict[str, Any]]:
        """Unanswered questions, the ones asked most often first."""
        log = load_gaps(gaps_path)
        return [g.model_dump(mode="json") for g in log.ranked()[:limit]]

    @app.get("/api/answers/resume")
    def answers_resume(title: str, description: str = "") -> dict[str, Any]:
        """Which stored resume the routing rules pick for a posting, and why.

        ``description`` is optional and weighted far below the title, because
        every posting's body mentions the whole stack. The reason is returned
        so the overlay can name the variant before attaching it: a silently
        wrong resume is invisible once the application is sent.

        ``path`` and ``exists`` are filled in when the bank sets a
        ``resume_root``; without one the caller is told to pick a file itself
        rather than being handed a guessed location.
        """
        bank = load_answers(answers_path)
        route = bank.route_resume(title, description)
        resolved = (
            Path(bank.resume_root).expanduser() / route.file
            if route.file and bank.resume_root
            else None
        )
        return {
            "title": title,
            "file": route.file,
            "path": str(resolved) if resolved else None,
            "exists": bool(resolved and resolved.is_file()),
            "reason": route.reason,
            "matched": route.matched,
            "ambiguous": route.ambiguous,
            "fallback": route.fallback,
            "confident": route.confident,
        }

    # ── the headed run ────────────────────────────────────────────────────
    #
    # These drive a real browser on this machine. There is deliberately no
    # route that submits an application: the only path to that is the Submit
    # button in a tab's own overlay, which calls into the runner process
    # directly. Nothing reachable over HTTP can send an application.

    def _runner() -> ApplyRunner:
        from job_sentinel.core.runner import get_runner

        return get_runner(
            answers_path=answers_path,
            gaps_path=gaps_path,
            receipts_path=receipts_path,
        )

    @app.post("/api/apply/run/start")
    async def apply_run_start(req: RunStartRequest) -> dict[str, Any]:
        """Open a browser and start filling the queued postings.

        The postings come from the tracker unless the caller names its own,
        which is how a single posting gets opened without disturbing a run.
        """
        from job_sentinel.config.settings import get_settings
        from job_sentinel.core.models import ApplicationStage
        from job_sentinel.db.repository import JobRepository

        postings: list[dict[str, str]] = [p.model_dump() for p in req.postings]
        if not postings:
            repo = JobRepository(get_settings().db_path)
            try:
                saved = repo.list_applications(stage=ApplicationStage.SAVED, limit=req.limit)
            finally:
                repo.close()
            from job_sentinel.core.runner import is_aggregator, is_refused

            # The tracker holds whatever the source gave, and roughly half of
            # it is listing sites. LinkedIn is dropped outright, and the rest
            # go behind the direct boards: an aggregator is a sign-in wall in
            # front of a form that lives on the employer's own site.
            usable = [
                {"url": a.url, "title": a.title, "company": a.employer}
                for a in saved
                if a.url and not getattr(a, "filled", False) and not is_refused(a.url)
            ]
            postings = sorted(usable, key=lambda p: is_aggregator(p["url"]))
        if not postings:
            raise HTTPException(status_code=409, detail="nothing is queued to apply to")
        try:
            return await _runner().start(postings, concurrency=req.concurrency)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/apply/run/status")
    def apply_run_status() -> dict[str, Any]:
        """Every open tab, and every question waiting on an answer."""
        return _runner().status()

    @app.post("/api/apply/run/answer")
    async def apply_run_answer(req: RunAnswerRequest) -> dict[str, Any]:
        """Answer a question that stopped a tab, and let it carry on.

        Stored in the answer bank by default, because the point of stopping
        rather than skipping is that the same question is never asked twice.
        """
        try:
            return await _runner().answer(
                req.label,
                req.value,
                kind=req.kind,
                remember=req.remember,
                note=req.note,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/apply/run/rescan")
    async def apply_run_rescan(tab: str) -> dict[str, Any]:
        """Fill one tab again, picking up anything answered since."""
        try:
            return await _runner().rescan(tab)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/apply/run/reopen")
    async def apply_run_reopen(tab: str) -> dict[str, Any]:
        """Open a closed tab's posting again and fill the form from scratch."""
        try:
            return await _runner().reopen(tab)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/apply/run/skip")
    async def apply_run_skip(tab: str) -> dict[str, Any]:
        """Give up on one posting and open the next in its place."""
        try:
            return await _runner().skip(tab)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/apply/run/shot")
    async def apply_run_shot(tab: str) -> Response:
        """A PNG of one tab, so the run can be watched from elsewhere."""
        try:
            png = await _runner().screenshot(tab)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(content=png, media_type="image/png")

    @app.post("/api/apply/run/stop")
    async def apply_run_stop() -> dict[str, Any]:
        """Close the browser. Anything unsubmitted stays unsubmitted."""
        return await _runner().stop()

    @app.post("/api/apply/receipt")
    def post_receipt(req: ReceiptReport) -> dict[str, Any]:
        """Record what a filling pass did to one posting.

        Reachable from an employer's page, like the gap endpoint, so the same
        caution applies: a page can write a receipt, but a receipt decides
        nothing. It cannot change the answer bank, and ``submitted`` is not
        settable here at all.
        """
        log, receipt = record_receipt(req.model_dump(), path=receipts_path)
        save_receipts(log, receipts_path)
        return {
            "url": receipt.url,
            "resume": receipt.resume,
            "counts": receipt.counts,
            "needs_attention": receipt.needs_attention,
            "total": len(log.receipts),
        }

    @app.get("/api/apply/receipts")
    def list_receipts(limit: int = 50, failures_only: bool = False) -> dict[str, Any]:
        """Recorded passes, newest first, with the totals across all of them.

        ``worst_fields`` is the actionable part: a label that repeatedly holds
        a value the form refuses means an adapter or a stored wording is
        wrong, and it names which.
        """
        log = load_receipts(receipts_path)
        rows = log.failures() if failures_only else log.receipts
        return {
            "totals": summarise(log.receipts),
            "worst_fields": [{"label": lbl, "failed": n} for lbl, n in log.worst_fields()],
            "receipts": [{**r.model_dump(mode="json"), "counts": r.counts} for r in rows[:limit]],
        }

    @app.post("/api/apply/receipt/submitted")
    def post_receipt_submitted(url: str) -> dict[str, Any]:
        """The applicant saying they submitted this one.

        Separate from the receipt itself so nothing in the filling path can
        reach it. Only a human marks an application sent.
        """
        log, moved = mark_submitted(url, path=receipts_path)
        if not moved:
            raise HTTPException(status_code=404, detail="no receipt for that posting")
        save_receipts(log, receipts_path)
        return {"url": url, "submitted": True}

    @app.get("/api/answers/resume/file", response_class=FileResponse)
    def answers_resume_file(title: str, description: str = "") -> FileResponse:
        """The routed resume itself, so a filling run can attach it.

        The filler needs the bytes, not a path: a page cannot read the disk,
        and handing a path to the browser would only move the problem. The
        variant and the reason ride along as headers so the overlay can name
        what it attached without a second request.

        The resolved file must sit under ``resume_root``. A routing rule is
        config, but config edited by hand, and ``../../.ssh/id_rsa`` in a
        ``file`` field should not become a download.
        """
        bank = load_answers(answers_path)
        route = bank.route_resume(title, description)
        if not route.file:
            raise HTTPException(status_code=404, detail=route.reason or "nothing routed")
        if not bank.resume_root:
            raise HTTPException(status_code=409, detail="answers.yaml sets no resume_root")

        root = Path(bank.resume_root).expanduser().resolve()
        target = (root / route.file).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(status_code=400, detail="routed file escapes resume_root")
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"routed resume is missing: {route.file}")

        return FileResponse(
            target,
            media_type="application/pdf",
            filename=target.name,
            headers={
                "X-Resume-Variant": route.file,
                "X-Resume-Reason": route.reason,
                "X-Resume-Confident": "1" if route.confident else "0",
                "Access-Control-Expose-Headers": (
                    "X-Resume-Variant, X-Resume-Reason, X-Resume-Confident"
                ),
            },
        )

    @app.post("/api/apply/find")
    def apply_find(req: ApplyFindRequest) -> dict[str, Any]:
        """Find, screen and queue in one pass.

        Unlike ``/api/sources/search``, which is ephemeral, anything eligible
        here is written to the tracker as a saved application, deduplicated on
        the posting URL against every application already tracked.
        """
        from job_sentinel.config.settings import get_settings
        from job_sentinel.core.pipeline import run_find
        from job_sentinel.db.repository import JobRepository
        from job_sentinel.sources.base import JobQuery

        settings = get_settings()
        query = JobQuery(
            keywords=req.keywords,
            location=req.location,
            remote=req.remote,
            job_type=req.job_type,
            salary_min=req.salary_min,
            date_posted_days=req.date_posted_days,
            radius_km=req.radius_km,
            seniority=req.seniority,
            company=req.company,
            limit=min(req.limit, 100),
        )

        sources = None
        if req.sources:
            sources = []
            for sid in req.sources:
                try:
                    sources.append(_instantiate_source_for_api(sid, settings))
                except Exception as exc:
                    logger.debug("Could not instantiate source '{}': {}", sid, exc)

        repo = JobRepository(db_path)
        try:
            report = run_find(
                query,
                settings,
                repo,
                sources=sources,
                screen=req.screen,
                timeout=req.timeout,
            )
        finally:
            repo.close()

        return {
            "summary": report.summary,
            "found": report.found,
            "screened": report.screened,
            "duplicates": report.duplicates,
            "counts": report.counts,
            "errors": report.errors,
            "queued": [a.model_dump(mode="json") for a in report.queued],
            "blocked": [
                {
                    "title": b.posting.title,
                    "employer": b.posting.employer,
                    "url": b.posting.portal_url,
                    "why": b.verdict.summary,
                    "quotes": [quote for _, quote in b.verdict.blockers],
                }
                for b in report.blocked
            ],
        }

    @app.get("/api/apply/queue")
    def apply_queue(limit: int = 50) -> list[dict[str, Any]]:
        """Applications waiting to be filled, newest first."""
        from job_sentinel.core.pipeline import is_filled
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            saved = repo.list_applications(stage=ApplicationStage.SAVED, limit=limit)
        finally:
            repo.close()
        return [{**a.model_dump(mode="json"), "filled": is_filled(a)} for a in saved]

    @app.get("/api/apply/next")
    def apply_next() -> dict[str, Any]:
        """The next queued application, with everything needed to fill it.

        One call rather than three, so a session opening a run of postings is
        not stitching the posting, the routed resume and the screen notes back
        together itself.
        """
        from job_sentinel.core.pipeline import next_to_fill
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            app_row = next_to_fill(repo)
        finally:
            repo.close()
        if app_row is None:
            return {"application": None, "resume": None}
        bank = load_answers(answers_path)
        resolved = bank.resume_path_for(app_row.title)
        return {
            "application": app_row.model_dump(mode="json"),
            "resume": {
                "file": bank.resume_for(app_row.title),
                "path": str(resolved) if resolved else None,
                "exists": bool(resolved and resolved.is_file()),
            },
        }

    @app.post("/api/apply/{app_id}/filled")
    def apply_mark_filled(app_id: str) -> dict[str, Any]:
        """Record that a form has been prefilled for this application.

        The stage stays ``saved``: nothing has been submitted, and recording an
        application the user never sent would be worse than useless. This only
        stops a run handing back the same posting over and over.
        """
        from job_sentinel.core.pipeline import mark_filled
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            updated = mark_filled(app_id, repo)
        finally:
            repo.close()
        if updated is None:
            raise HTTPException(status_code=404, detail=f"no application {app_id!r}")
        return updated.model_dump(mode="json")

    @app.get("/api/fieldmap", response_model=FieldMap)
    def get_fieldmap() -> FieldMap:
        """Every form wording the filler has been taught."""
        return load_fieldmap(fieldmap_path)

    @app.post("/api/fieldmap/learn", response_model=LearnedLabel)
    def learn_label(req: LearnLabelRequest) -> LearnedLabel:
        """Teach the filler that a wording means a stored answer.

        Rejects an unknown field id rather than writing a mapping that would
        silently resolve to nothing on the next form.
        """
        bank = load_answers(answers_path)
        if not any(f.id == req.field_id for f in bank.fields):
            raise HTTPException(
                status_code=404,
                detail=f"no field {req.field_id!r} in the answer bank",
            )
        learned_map = load_fieldmap(fieldmap_path)
        entry = learned_map.learn(req.label, req.field_id, req.ats)
        save_fieldmap(learned_map, fieldmap_path)
        return entry

    @app.delete("/api/fieldmap/{label:path}")
    def forget_label(label: str, ats: str = "any") -> dict[str, bool]:
        """Drop a wording the filler learned wrongly."""
        learned_map = load_fieldmap(fieldmap_path)
        removed = learned_map.forget(label, ats)
        if removed:
            save_fieldmap(learned_map, fieldmap_path)
        return {"removed": removed}

    @app.get("/api/jobs", response_model=list[JobPosting])
    def list_jobs(limit: int = 20) -> list[JobPosting]:
        from job_sentinel.db.repository import JobRepository

        if not db_path.is_file():
            return []
        repo = JobRepository(db_path)
        try:
            return repo.get_recent_jobs(limit=limit)
        finally:
            repo.close()

    @app.post("/api/jobs/{posting_id}/status", response_model=JobPosting)
    def set_job_status(posting_id: str, req: StatusRequest) -> JobPosting:
        from job_sentinel.db.repository import JobRepository

        if not db_path.is_file():
            raise HTTPException(status_code=404, detail="No job database yet")
        repo = JobRepository(db_path)
        try:
            if not repo.update_status(posting_id, req.status):
                raise HTTPException(status_code=404, detail=f"Posting {posting_id} not found")
            job = repo.get_job(posting_id)
        finally:
            repo.close()
        if job is None:  # pragma: no cover - defensive
            raise HTTPException(status_code=404, detail=f"Posting {posting_id} not found")
        return job

    @app.get("/api/stats")
    def db_stats() -> dict[str, int]:
        """Counts per tracking status — the UI twin of `job-sentinel db stats`."""
        from job_sentinel.db.repository import JobRepository

        if not db_path.is_file():
            return {}
        repo = JobRepository(db_path)
        try:
            return repo.get_stats()
        finally:
            repo.close()

    # ── documents directory (sibling of db_path) ─────────────────────────
    _docs_dir = db_path.parent / "documents"
    _docs_dir.mkdir(parents=True, exist_ok=True)

    # ── Applications ──────────────────────────────────────────────────────

    @app.get("/api/applications/stats")
    def applications_stats() -> dict[str, int]:
        """Count of tracked applications per stage plus total."""
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            return repo.application_stats()
        finally:
            repo.close()

    @app.get("/api/applications/analytics")
    def applications_analytics() -> dict[str, object]:
        """
        Richer analytics over the local application tracker:
        - funnel: stage counts + pct_of_applied conversion rates
        - overall_response_rate: % of applied that reached interviewing/offer
        - by_source: per-source response rates (which boards convert best)
        - weekly_volume: application cadence over the last 8 weeks
        """
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            return repo.application_analytics()
        finally:
            repo.close()

    @app.get("/api/applications")
    def list_applications(
        stage: ApplicationStage | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            apps = repo.list_applications(stage=stage, limit=limit)
        finally:
            repo.close()
        return [a.model_dump(mode="json") for a in apps]

    @app.post("/api/applications")
    def create_application(req: ApplicationCreateRequest, request: Request) -> dict[str, Any]:
        """
        Create a tracked application.

        Pass ``posting_id`` to populate fields from a stored JobPosting (stage
        defaults to APPLIED in that case).  Otherwise supply manual fields.
        """
        if auth_mode != "off" and _bearer_user(request) is None:
            raise HTTPException(status_code=401, detail="Login required.")

        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            if req.posting_id:
                posting = repo.get_job(req.posting_id)
                if posting is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Posting {req.posting_id} not found.",
                    )
                app = Application(
                    title=req.title or posting.title,
                    employer=req.employer or posting.employer,
                    location=req.location or posting.location,
                    url=req.url or posting.portal_url,
                    source=req.source or posting.source_adapter,
                    stage=req.stage
                    if req.stage != ApplicationStage.SAVED
                    else ApplicationStage.APPLIED,
                    salary=req.salary,
                    applied_date=req.applied_date,
                    deadline=req.deadline or posting.deadline,
                    notes=req.notes,
                    posting_id=req.posting_id,
                    resume_document_id=req.resume_document_id,
                )
            else:
                app = Application(
                    title=req.title,
                    employer=req.employer,
                    location=req.location,
                    url=req.url,
                    source=req.source,
                    stage=req.stage,
                    salary=req.salary,
                    applied_date=req.applied_date,
                    deadline=req.deadline,
                    notes=req.notes,
                    posting_id=req.posting_id,
                    resume_document_id=req.resume_document_id,
                )
            result = repo.create_application(app)
        finally:
            repo.close()
        return result.model_dump(mode="json")

    @app.get("/api/applications/export")
    def export_applications(fmt: str = "csv") -> StreamingResponse:
        """Export all tracked applications as CSV or JSON.

        Query params
        ------------
        fmt : "csv" (default) | "json"
        """
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            apps = repo.list_applications(limit=10_000)
        finally:
            repo.close()

        if fmt == "json":
            import json

            payload = json.dumps(
                [a.model_dump(mode="json") for a in apps],
                indent=2,
            )
            return StreamingResponse(
                io.BytesIO(payload.encode()),
                media_type="application/json",
                headers={"Content-Disposition": "attachment; filename=applications.json"},
            )

        # CSV (default)
        csv_fields = [
            "id",
            "title",
            "employer",
            "location",
            "url",
            "source",
            "stage",
            "salary",
            "applied_date",
            "deadline",
            "notes",
            "created_at",
            "updated_at",
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        for a in apps:
            row = a.model_dump(mode="json")
            row["stage"] = a.stage.value if hasattr(a.stage, "value") else str(a.stage)
            writer.writerow(row)
        return StreamingResponse(
            io.BytesIO(buf.getvalue().encode()),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=applications.csv"},
        )

    @app.get("/api/applications/{app_id}")
    def get_application(app_id: str) -> dict[str, Any]:
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            app = repo.get_application(app_id)
        finally:
            repo.close()
        if app is None:
            raise HTTPException(status_code=404, detail=f"Application {app_id} not found.")
        return app.model_dump(mode="json")

    @app.patch("/api/applications/{app_id}")
    def patch_application(
        app_id: str,
        req: ApplicationPatchRequest,
        request: Request,
    ) -> dict[str, Any]:
        if auth_mode != "off" and _bearer_user(request) is None:
            raise HTTPException(status_code=401, detail="Login required.")

        from job_sentinel.db.repository import JobRepository

        updates = {k: v for k, v in req.model_dump(exclude_unset=True).items() if v is not None}
        repo = JobRepository(db_path)
        try:
            found = repo.update_application(app_id, **updates)
            if not found:
                raise HTTPException(status_code=404, detail=f"Application {app_id} not found.")
            app = repo.get_application(app_id)
        finally:
            repo.close()
        if app is None:  # pragma: no cover — defensive
            raise HTTPException(status_code=404, detail=f"Application {app_id} not found.")
        return app.model_dump(mode="json")

    @app.delete("/api/applications/{app_id}")
    def delete_application(app_id: str, request: Request) -> dict[str, bool]:
        if auth_mode != "off" and _bearer_user(request) is None:
            raise HTTPException(status_code=401, detail="Login required.")

        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            found = repo.delete_application(app_id)
        finally:
            repo.close()
        if not found:
            raise HTTPException(status_code=404, detail=f"Application {app_id} not found.")
        return {"ok": True}

    # ── Generated Documents ───────────────────────────────────────────────

    @app.get("/api/documents")
    def list_documents(
        kind: DocumentKind | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            docs = repo.list_documents(kind=kind, limit=limit)
        finally:
            repo.close()
        return [d.model_dump(mode="json") for d in docs]

    @app.get("/api/documents/{doc_id}/file")
    def document_file(doc_id: str) -> FileResponse:
        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            doc = repo.get_document(doc_id)
        finally:
            repo.close()
        if doc is None:
            raise HTTPException(status_code=404, detail=f"Document {doc_id} not found.")
        p = Path(doc.file_path)
        if not p.is_file():
            raise HTTPException(status_code=404, detail="File not found on disk.")
        return FileResponse(p, media_type="application/pdf", filename=p.name)

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str, request: Request) -> dict[str, bool]:
        if auth_mode != "off" and _bearer_user(request) is None:
            raise HTTPException(status_code=401, detail="Login required.")

        from job_sentinel.db.repository import JobRepository

        repo = JobRepository(db_path)
        try:
            doc = repo.get_document(doc_id)
            if doc is None:
                raise HTTPException(status_code=404, detail=f"Document {doc_id} not found.")
            repo.delete_document(doc_id)
        finally:
            repo.close()
        # Best-effort file removal.
        if doc.file_path:
            import contextlib

            with contextlib.suppress(OSError):
                Path(doc.file_path).unlink(missing_ok=True)
        return {"ok": True}

    @app.get("/api/ops/status")
    def ops_status() -> dict[str, Any]:
        """Session/login/scrape/watcher state in one snapshot (polled by the UI)."""
        return get_runner().status()

    @app.post("/api/ops/login")
    def ops_login(req: LoginRequest) -> dict[str, bool]:
        """Start the interactive portal login (opens a browser on this machine)."""
        try:
            get_runner().start_login(timeout=req.timeout)
        except OpsConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail="That operation can't run right now — another job is in progress "
                "(or a login browser is open). Wait for it to finish, then retry.",
            ) from exc
        except OpsConfigError as exc:
            raise HTTPException(
                status_code=503,
                detail="Configuration error — check your .env (PORTAL_* / TELEGRAM_* "
                "variables are required).",
            ) from exc
        return {"started": True}

    @app.post("/api/ops/session/check")
    def ops_session_check() -> dict[str, Any]:
        """Headless probe: is the saved portal session still valid?"""
        try:
            return get_runner().check_session()
        except OpsConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail="That operation can't run right now — another job is in progress "
                "(or a login browser is open). Wait for it to finish, then retry.",
            ) from exc
        except OpsConfigError as exc:
            raise HTTPException(
                status_code=503,
                detail="Configuration error — check your .env (PORTAL_* / TELEGRAM_* "
                "variables are required).",
            ) from exc

    @app.post("/api/ops/scrape")
    def ops_scrape(req: ScrapeRequest) -> dict[str, bool]:
        """Run one scrape cycle in the background (dry-run unless `send`)."""
        try:
            get_runner().start_scrape(send=req.send)
        except OpsConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail="That operation can't run right now — another job is in progress "
                "(or a login browser is open). Wait for it to finish, then retry.",
            ) from exc
        except OpsConfigError as exc:
            raise HTTPException(
                status_code=503,
                detail="Configuration error — check your .env (PORTAL_* / TELEGRAM_* "
                "variables are required).",
            ) from exc
        return {"started": True}

    @app.post("/api/ops/watcher/start")
    def ops_watcher_start() -> dict[str, bool]:
        """Start continuous monitoring (the UI twin of `job-sentinel run`)."""
        try:
            get_runner().start_watcher()
        except OpsConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail="That operation can't run right now — another job is in progress "
                "(or a login browser is open). Wait for it to finish, then retry.",
            ) from exc
        except OpsConfigError as exc:
            raise HTTPException(
                status_code=503,
                detail="Configuration error — check your .env (PORTAL_* / TELEGRAM_* "
                "variables are required).",
            ) from exc
        return {"running": True}

    @app.post("/api/ops/watcher/stop")
    def ops_watcher_stop() -> dict[str, bool]:
        """Stop continuous monitoring."""
        try:
            get_runner().stop_watcher()
        except OpsConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail="That operation can't run right now — another job is in progress "
                "(or a login browser is open). Wait for it to finish, then retry.",
            ) from exc
        return {"running": False}

    @app.get("/api/llm/status")
    def llm_status() -> dict[str, Any]:
        """
        LLM provider health snapshot.

        Legacy keys (base_url, reachable, chat_model, chat_ready,
        embed_model, embed_ready) are preserved for the existing web UI.
        New keys (chat, embed sub-objects) expose the provider detail.
        """
        from job_sentinel.config.settings import LLMSettings
        from job_sentinel.documents.providers import build_chat_backend, build_embed_backend

        cfg = LLMSettings()
        chat_be = build_chat_backend(cfg)
        embed_be = build_embed_backend(cfg)

        chat_reachable = chat_be.available()
        chat_ready = chat_be.ready()
        embed_reachable = embed_be.available()
        embed_ready = embed_be.ready()

        # Legacy keys — do NOT remove (web/studio uses them).
        legacy_base = cfg.chat_base_url_resolved
        return {
            "base_url": legacy_base,
            "reachable": chat_reachable,
            "chat_model": cfg.chat_model_resolved,
            "chat_ready": chat_ready,
            "embed_model": cfg.embed_model_resolved,
            "embed_ready": embed_ready,
            # New keys for the richer UI panel.
            "chat": {
                "provider": cfg.chat_provider,
                "model": cfg.chat_model_resolved,
                "base_url": cfg.chat_base_url_resolved,
                "reachable": chat_reachable,
                "ready": chat_ready,
            },
            "embed": {
                "provider": cfg.embed_provider,
                "model": cfg.embed_model_resolved,
                "base_url": cfg.embed_base_url_resolved,
                "reachable": embed_reachable,
                "ready": embed_ready,
            },
        }

    @app.get("/api/llm/config")
    def llm_config() -> dict[str, Any]:
        """Return current LLM config (API keys masked, never raw)."""
        from job_sentinel.config.settings import LLMSettings
        from job_sentinel.documents.providers import PROVIDER_DEFAULTS

        cfg = LLMSettings()
        return {
            "chat": {
                "provider": cfg.chat_provider,
                "model": cfg.chat_model_resolved,
                "base_url": cfg.chat_base_url_resolved,
                "api_key_set": bool(cfg.chat_api_key),
                "api_key_masked": _mask_key(cfg.chat_api_key),
            },
            "embed": {
                "provider": cfg.embed_provider,
                "model": cfg.embed_model_resolved,
                "base_url": cfg.embed_base_url_resolved,
                "api_key_set": bool(cfg.embed_api_key),
                "api_key_masked": _mask_key(cfg.embed_api_key),
            },
            "providers": [
                {
                    "id": pid,
                    "label": info.label,
                    "default_base_url": info.base_url,
                    "requires_key": info.requires_key,
                    "supports_embeddings": info.supports_embeddings,
                }
                for pid, info in PROVIDER_DEFAULTS.items()
            ],
        }

    @app.put("/api/llm/config")
    def llm_config_put(req: LLMConfigPutRequest, request: Request) -> dict[str, Any]:
        """
        Persist LLM provider settings to .env (atomic write).

        Only the LLM-related keys are touched; unrelated lines are preserved.
        Clears the settings cache so the next request picks up the new values.
        """
        # Require auth for mutating config when auth is enabled.
        if auth_mode != "off" and _bearer_user(request) is None:
            raise HTTPException(status_code=401, detail="Login required to change LLM config.")
        updates: dict[str, str] = {}
        if req.chat.provider:
            updates["CHAT_PROVIDER"] = req.chat.provider
        if req.chat.model:
            updates["CHAT_MODEL"] = req.chat.model
        if req.chat.base_url is not None:
            updates["CHAT_BASE_URL"] = req.chat.base_url
        if req.chat.api_key is not None:
            updates["CHAT_API_KEY"] = req.chat.api_key

        if req.embed.provider:
            updates["EMBED_PROVIDER"] = req.embed.provider
        if req.embed.model:
            updates["EMBED_MODEL"] = req.embed.model
        if req.embed.base_url is not None:
            updates["EMBED_BASE_URL"] = req.embed.base_url
        if req.embed.api_key is not None:
            updates["EMBED_API_KEY"] = req.embed.api_key

        _update_env_file(updates)

        from job_sentinel.config.settings import get_settings

        get_settings.cache_clear()
        return llm_config()

    @app.post("/api/llm/test")
    def llm_test(req: LLMTestRequest, request: Request) -> dict[str, Any]:
        """
        Live test of the configured chat or embed backend.

        Builds the backend from the current saved config, makes a minimal
        call, and returns {ok, detail, latency_ms}.  Never exposes secrets
        in the detail message.
        """
        import time

        if auth_mode != "off" and _bearer_user(request) is None:
            raise HTTPException(status_code=401, detail="Login required to test LLM config.")
        from job_sentinel.config.settings import LLMSettings
        from job_sentinel.documents.providers import build_chat_backend, build_embed_backend

        cfg = LLMSettings()
        start = time.monotonic()
        try:
            if req.target == "chat":
                backend = build_chat_backend(cfg)
                if not backend.available():
                    return {"ok": False, "detail": "Backend not reachable.", "latency_ms": None}
                backend.chat(
                    "You are a test assistant.", [{"role": "user", "content": "Say 'ok'."}]
                )
            elif req.target == "embed":
                backend_e = build_embed_backend(cfg)
                if not backend_e.available():
                    return {
                        "ok": False,
                        "detail": "Embed backend not reachable.",
                        "latency_ms": None,
                    }
                backend_e.embed(["ping"])
            else:
                return {
                    "ok": False,
                    "detail": "target must be 'chat' or 'embed'.",
                    "latency_ms": None,
                }
        except Exception as exc:
            # Never include the exception repr directly — it could contain API key fragments.
            safe = type(exc).__name__
            return {"ok": False, "detail": f"Request failed: {safe}", "latency_ms": None}
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return {"ok": True, "detail": "ok", "latency_ms": elapsed_ms}

    # ── Job Sources ───────────────────────────────────────────────────────────

    @app.get("/api/sources")
    def list_sources_status() -> dict[str, Any]:
        """Return status info for every known job source."""
        from job_sentinel.config.settings import get_settings
        from job_sentinel.sources.registry import all_sources_status

        settings = get_settings()
        return {"sources": all_sources_status(settings)}

    @app.put("/api/sources/config")
    def put_sources_config(req: SourceConfigRequest, request: Request) -> dict[str, Any]:
        """
        Persist job-source settings to .env and return updated status.

        API keys are written via _update_env_file — raw keys are never
        echoed back; the response returns configured booleans only.
        """
        if auth_mode != "off" and _bearer_user(request) is None:
            raise HTTPException(status_code=401, detail="Login required to change source config.")

        from job_sentinel.config.settings import get_settings

        updates: dict[str, str] = {}
        if req.enabled_sources is not None:
            updates["JOB_SOURCES_ENABLED"] = ",".join(req.enabled_sources)
        if req.keys is not None:
            keys_map = {
                "ADZUNA_APP_ID": req.keys.ADZUNA_APP_ID,
                "ADZUNA_APP_KEY": req.keys.ADZUNA_APP_KEY,
                "ADZUNA_COUNTRY": req.keys.ADZUNA_COUNTRY,
                "USAJOBS_API_KEY": req.keys.USAJOBS_API_KEY,
                "USAJOBS_EMAIL": req.keys.USAJOBS_EMAIL,
                "THEMUSE_API_KEY": req.keys.THEMUSE_API_KEY,
            }
            for env_key, val in keys_map.items():
                if val is not None:
                    updates[env_key] = val

        if updates:
            _update_env_file(updates)
            get_settings.cache_clear()

        return list_sources_status()

    @app.post("/api/sources/search")
    def sources_search(req: SourceSearchRequest) -> dict[str, Any]:
        """
        Search for jobs across enabled sources.

        Results are ephemeral — not written to the DB. The user later
        "tracks" one via POST /api/applications.
        """
        from job_sentinel.config.settings import get_settings
        from job_sentinel.sources.base import JobQuery
        from job_sentinel.sources.registry import build_enabled_sources
        from job_sentinel.sources.search import aggregate_search

        settings = get_settings()
        capped_limit = min(req.limit, 100)

        query = JobQuery(
            keywords=req.keywords,
            location=req.location,
            remote=req.remote,
            job_type=req.job_type,
            salary_min=req.salary_min,
            date_posted_days=req.date_posted_days,
            radius_km=req.radius_km,
            seniority=req.seniority,
            company=req.company,
            limit=capped_limit,
        )

        if req.sources:
            # Restrict to explicitly requested source IDs
            sources = []
            for sid in req.sources:
                try:
                    instance = _instantiate_source_for_api(sid, settings)
                    sources.append(instance)
                except Exception as exc:
                    from loguru import logger as _log

                    _log.debug("Could not instantiate source '{}': {}", sid, exc)
        else:
            sources = build_enabled_sources(settings)

        response = aggregate_search(query, sources)
        return {
            "results": [j.model_dump(mode="json") for j in response.results],
            "errors": [e.model_dump() for e in response.errors],
            "counts": response.counts,
        }

    @app.post("/api/sources/company")
    def sources_company(req: CompanyBoardRequest) -> dict[str, Any]:
        """Fetch all current openings from a company's public ATS board."""
        from job_sentinel.sources.company_boards import SUPPORTED_ATS, fetch_company_board

        ats = req.ats.strip().lower()
        slug = req.slug.strip()

        if not ats or not slug:
            raise HTTPException(status_code=400, detail="Both 'ats' and 'slug' are required.")
        if ats not in SUPPORTED_ATS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported ATS: {ats!r}. Supported: {sorted(SUPPORTED_ATS)}",
            )

        try:
            jobs = fetch_company_board(ats, slug)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            # Log the cause server-side; return a generic message so internal
            # detail (URLs, transport errors, traces) never reaches the client.
            from loguru import logger as _log

            _log.warning("Company board fetch failed for {}/{}: {}", ats, slug, exc)
            raise HTTPException(
                status_code=404,
                detail=f"Could not fetch the {ats} board for {slug!r}.",
            ) from exc

        return {"results": [j.model_dump(mode="json") for j in jobs]}

    @app.post("/api/resume/tailor", response_model=TailorResult)
    def tailor_resume(req: TailorRequest) -> TailorResult:
        return KeywordTailor().tailor(load_profile(profile_path), req.job_description)

    @app.post("/api/match", response_model=MatchResult)
    def match_job(req: MatchRequest) -> MatchResult:
        """
        Score how well the stored profile fits a job.

        Supply either ``job_description`` (raw text) or ``posting_id`` (loads
        the stored JobPosting and extracts its description).  Returns a
        :class:`MatchResult` with a blended ATS + semantic score, verdict,
        and an optional AI-grounded rationale.
        """
        # ── Resolve job text ──────────────────────────────────────────────────
        jd: str = ""
        if req.posting_id:
            from job_sentinel.db.repository import JobRepository

            if not db_path.is_file():
                raise HTTPException(status_code=404, detail="No job database yet.")
            repo = JobRepository(db_path)
            try:
                job = repo.get_job(req.posting_id)
            finally:
                repo.close()
            if job is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Posting {req.posting_id!r} not found.",
                )
            # Build text from all available fields — richer than snippet alone.
            parts: list[str] = [job.title, job.employer, job.job_type]
            raw_data = job.raw_data or {}
            detail = raw_data.get("detail") or {}
            if isinstance(detail, dict):
                desc = detail.get("description") or ""
                if desc:
                    parts.append(str(desc))
            if job.description_snippet:
                parts.append(job.description_snippet)
            jd = " ".join(p for p in parts if p)
        elif req.job_description is not None:
            jd = req.job_description.strip()

        if not jd:
            raise HTTPException(
                status_code=400,
                detail="Provide a non-empty 'job_description' or a valid 'posting_id'.",
            )

        # ── Load profile ──────────────────────────────────────────────────────
        profile = load_profile(profile_path)
        if profile.is_empty():
            raise HTTPException(status_code=400, detail="Profile is empty; create one first.")

        return match_profile_to_job(profile, jd, use_ai=req.ai)

    @app.post("/api/resume/build")
    def build_resume(req: BuildRequest) -> FileResponse:
        """Render a PDF and return it. 503 if the LaTeX engine isn't installed."""
        from job_sentinel.db.repository import JobRepository
        from job_sentinel.documents import RenderError, build_resume_pdf

        profile = load_profile(profile_path)
        if profile.is_empty():
            raise HTTPException(status_code=400, detail="Profile is empty; create one first.")

        tailor_result = None
        if req.job_description:
            tailor = _resolve_tailor(use_ai=req.ai)
            tailor_result = tailor.tailor(profile, req.job_description)
            profile = tailor_result.profile

        doc_id = uuid.uuid4().hex
        out = _docs_dir / f"{doc_id}.pdf"
        try:
            pdf = build_resume_pdf(profile, out)
        except RenderError as exc:
            # Log the underlying LaTeX/subprocess error server-side; return a
            # generic, actionable message so internal paths/traces never leak.
            from loguru import logger as _log

            _log.warning("PDF render failed: {}", exc)
            raise HTTPException(
                status_code=503,
                detail="Could not render the PDF — is the LaTeX engine (Tectonic) installed?",
            ) from exc

        # Persist a GeneratedDocument record.
        provider_str = _resolve_provider_str(use_ai=req.ai)
        doc = GeneratedDocument(
            id=doc_id,
            kind=DocumentKind.RESUME,
            file_path=str(pdf),
            ats_score=tailor_result.score_pct if tailor_result else None,
            provider=provider_str,
            tailored=req.ai,
            job_snippet=req.job_description[:300],
        )
        tex_candidate = pdf.with_suffix(".tex")
        if tex_candidate.is_file():
            doc.tex_path = str(tex_candidate)

        repo = JobRepository(db_path)
        try:
            repo.create_document(doc)
        finally:
            repo.close()

        file_resp = FileResponse(pdf, media_type="application/pdf", filename="resume.pdf")
        file_resp.headers["X-Document-Id"] = doc_id
        return file_resp

    @app.post("/api/chat", response_model=ChatReply)
    def chat(req: ChatRequest) -> ChatReply:
        """The Sentinel assistant: data questions answered from real state, rest via local LLM."""
        if req.messages[-1].role != "user":
            raise HTTPException(status_code=422, detail="The last message must be from the user.")
        return chat_answer(
            req.messages,
            profile_path=profile_path,
            db_path=db_path,
            client_factory=_resolve_ollama,
        )

    @app.post("/api/interview/questions", response_model=InterviewQuestionsResponse)
    def interview_questions(req: InterviewQuestionsRequest) -> InterviewQuestionsResponse:
        """
        Generate mock interview questions for a given job description + profile.

        Uses the local LLM if available; falls back to a curated set of
        universal questions derived from role keywords so the endpoint is
        always useful even without Ollama running.
        """
        profile = load_profile(profile_path)
        return _generate_interview_questions(req, profile)

    @app.post("/api/resume/cover")
    def build_cover(req: CoverRequest) -> FileResponse:
        """Render a cover-letter PDF. 503 if the LaTeX engine isn't installed."""
        from datetime import date

        from job_sentinel.db.repository import JobRepository
        from job_sentinel.documents import (
            RenderError,
            build_cover_letter_pdf,
            cover_letter_paragraphs,
        )

        profile = load_profile(profile_path)
        if profile.is_empty():
            raise HTTPException(status_code=400, detail="Profile is empty; create one first.")

        client = _resolve_ollama() if req.ai else None
        paragraphs = cover_letter_paragraphs(
            profile,
            role=req.role,
            company=req.company,
            job_description=req.job_description,
            client=client,
        )
        doc_id = uuid.uuid4().hex
        out = _docs_dir / f"{doc_id}.pdf"
        try:
            pdf = build_cover_letter_pdf(
                profile,
                paragraphs,
                out,
                role=req.role,
                company=req.company,
                today=date.today().strftime("%B %d, %Y"),
            )
        except RenderError as exc:
            # Log the underlying LaTeX/subprocess error server-side; return a
            # generic, actionable message so internal paths/traces never leak.
            from loguru import logger as _log

            _log.warning("PDF render failed: {}", exc)
            raise HTTPException(
                status_code=503,
                detail="Could not render the PDF — is the LaTeX engine (Tectonic) installed?",
            ) from exc

        provider_str = _resolve_provider_str(use_ai=req.ai)
        doc = GeneratedDocument(
            id=doc_id,
            kind=DocumentKind.COVER_LETTER,
            title=req.role,
            employer=req.company,
            file_path=str(pdf),
            provider=provider_str,
            tailored=req.ai,
            job_snippet=req.job_description[:300],
        )
        tex_candidate = pdf.with_suffix(".tex")
        if tex_candidate.is_file():
            doc.tex_path = str(tex_candidate)

        repo = JobRepository(db_path)
        try:
            repo.create_document(doc)
        finally:
            repo.close()

        file_resp = FileResponse(pdf, media_type="application/pdf", filename="cover_letter.pdf")
        file_resp.headers["X-Document-Id"] = doc_id
        return file_resp

    return app


def _instantiate_source_for_api(source_id: str, settings: Any) -> Any:
    """Instantiate a single source with keys from settings (used by sources_search)."""
    from job_sentinel.sources.registry import _instantiate_source

    return _instantiate_source(source_id, settings)


def _resolve_ollama() -> OllamaClient | None:
    """
    Return a ready chat backend as an OllamaClient-compatible object, or None.

    Uses the multi-provider factory so this path benefits from CHAT_PROVIDER /
    CHAT_MODEL overrides while remaining backward-compatible with callers that
    only need available() / has_model() / chat() / chat_json().
    """
    from job_sentinel.config.settings import LLMSettings
    from job_sentinel.documents.providers import build_chat_backend

    cfg = LLMSettings()
    backend = build_chat_backend(cfg)
    return backend if (backend.available() and backend.ready()) else None  # type: ignore[return-value]


def _resolve_provider_str(*, use_ai: bool) -> str:
    """Return a human-readable provider/model string for document records."""
    if not use_ai:
        return "deterministic"
    try:
        from job_sentinel.config.settings import LLMSettings

        cfg = LLMSettings()
        return f"{cfg.chat_provider}/{cfg.chat_model_resolved}"
    except Exception:
        return "deterministic"


def _resolve_tailor(*, use_ai: bool) -> Tailor:
    """Pick the LLM tailor if requested and reachable, else the keyword tailor."""
    base: Tailor = KeywordTailor()
    if not use_ai:
        return base
    from job_sentinel.config.settings import LLMSettings
    from job_sentinel.documents.llm import LLMTailor
    from job_sentinel.documents.providers import build_chat_backend

    cfg = LLMSettings()
    backend = build_chat_backend(cfg)
    if backend.available() and backend.ready():
        return LLMTailor(backend)
    return base


_B = "Behavioural"
_C = "Culture fit"
_T = "Technical"
_R = "Role-specific"
_FALLBACK_QUESTIONS: list[dict[str, str]] = [
    {"category": _B, "question": "Tell me about a time you had to learn a new technology quickly."},
    {"category": _B, "question": "Describe a project where you had to collaborate across teams."},
    {
        "category": _B,
        "question": "How do you handle disagreements with teammates about technical decisions?",
    },
    {
        "category": _B,
        "question": "Tell me about a time you received critical feedback. How did you respond?",
    },
    {
        "category": _B,
        "question": "Walk me through a challenging bug you debugged and how you found the root cause.",  # noqa: E501
    },
    {"category": _C, "question": "Why are you interested in this role and company specifically?"},
    {"category": _C, "question": "What does a healthy engineering culture look like to you?"},
    {"category": _C, "question": "How do you stay current with developments in your field?"},
    {
        "category": _T,
        "question": "How would you design a system that needs to scale to millions of users?",
    },
    {"category": _T, "question": "Explain the trade-offs between SQL and NoSQL databases."},
    {"category": _T, "question": "How do you approach writing testable code?"},
    {"category": _T, "question": "What's your process for reviewing someone else's code?"},
    {"category": _R, "question": "What's the most complex project you've shipped end-to-end?"},
    {
        "category": _R,
        "question": "How do you balance shipping fast with maintaining code quality?",
    },
    {
        "category": _R,
        "question": "Walk me through how you'd approach a brand-new codebase you've never seen.",
    },
]


def _generate_interview_questions(
    req: InterviewQuestionsRequest,
    profile: Any,
) -> InterviewQuestionsResponse:
    """
    Generate interview questions for the given JD + profile.

    LLM path: build a compact profile summary + JD excerpt, ask the model to
    produce categorised questions as a JSON array, return them.
    Fallback: slice the curated universal list to the requested count.
    """
    from job_sentinel.core.text import strip_html

    jd = strip_html(req.job_description)[:3000] if req.job_description else ""
    role_hint = req.role or (jd.splitlines()[0][:80] if jd else "Software Engineer")

    # ── Build profile summary for grounding ──────────────────────────────────
    profile_lines: list[str] = []
    if not profile.is_empty():
        if hasattr(profile, "basics") and profile.basics:
            b = profile.basics
            profile_lines.append(f"Candidate: {b.name}")
            if b.headline:
                profile_lines.append(f"Headline: {b.headline}")
        if hasattr(profile, "skills") and profile.skills:
            skill_list = [s for grp in profile.skills for s in grp.skills]
            profile_lines.append(f"Skills: {', '.join(skill_list[:20])}")
        if hasattr(profile, "experience") and profile.experience:
            recent = profile.experience[:2]
            for exp in recent:
                profile_lines.append(f"Role: {exp.role} at {exp.company}")
    profile_summary = "\n".join(profile_lines) if profile_lines else "No profile loaded."

    # ── Try LLM path ─────────────────────────────────────────────────────────
    if req.ai:
        try:
            from job_sentinel.config.settings import LLMSettings
            from job_sentinel.documents.providers import build_chat_backend

            cfg = LLMSettings()
            backend = build_chat_backend(cfg)
            if backend.available() and backend.ready():
                system = (
                    "You are an interview-prep assistant. Generate mock interview questions "
                    "tailored to the candidate's profile and the job description. "
                    "Return ONLY a JSON array, no prose, no markdown fences. "
                    "Each element must have exactly two string fields: "
                    '"category" (one of: Behavioural, Technical, Role-specific, Culture fit) '
                    f'and "question". Produce exactly {req.count} questions.'
                )
                user_parts = [f"Profile:\n{profile_summary}"]
                if jd:
                    user_parts.append(f"\nJob description (excerpt):\n{jd[:2000]}")
                else:
                    user_parts.append(f"\nRole: {role_hint}")
                user_parts.append(
                    f"\nGenerate exactly {req.count} interview questions as a JSON array."
                )
                raw = backend.chat(system, [{"role": "user", "content": "\n".join(user_parts)}])
                # Strip markdown fences if present
                raw = raw.strip()
                if raw.startswith("```"):
                    raw = "\n".join(raw.splitlines()[1:])
                    if raw.endswith("```"):
                        raw = raw[: raw.rfind("```")]
                import json

                items = json.loads(raw)
                questions = [
                    InterviewQuestion(
                        category=str(item.get("category", "General")),
                        question=str(item.get("question", "")),
                    )
                    for item in items
                    if item.get("question")
                ]
                if questions:
                    return InterviewQuestionsResponse(
                        questions=questions[: req.count],
                        source="llm",
                        role_hint=role_hint,
                    )
        except Exception as exc:
            logger.debug("Interview LLM path failed, using fallback: {}", exc)

    # ── Deterministic fallback ────────────────────────────────────────────────
    fallback = [InterviewQuestion(**q) for q in _FALLBACK_QUESTIONS]
    return InterviewQuestionsResponse(
        questions=fallback[: req.count],
        source="deterministic",
        role_hint=role_hint,
    )


def _mask_key(key: str) -> str:
    """Return a masked representation: 'sk-…XXXX' or '' if unset."""
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:3] + "…" + key[-4:]


def _update_env_file(updates: dict[str, str]) -> None:
    """
    Atomically update or append LLM-related keys in the .env file.

    Reads the existing file, updates only the specified keys, then writes
    via a temp-file + rename to avoid partial writes.  Lines for unrelated
    keys are preserved verbatim.
    """
    import os
    import tempfile

    from job_sentinel.config.settings import _ENV_FILE

    # One value is one line. A line break would let it add settings of its own.
    if any(len(f"{value}x".splitlines()) > 1 for value in updates.values()):
        raise HTTPException(status_code=422, detail="Settings values cannot contain line breaks.")

    env_path = Path(_ENV_FILE)
    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True)

    remaining = dict(updates)  # keys still to be written
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in remaining:
            new_lines.append(f"{key}={remaining.pop(key)}\n")
        else:
            new_lines.append(line)

    # Append any keys that weren't already in the file.
    for key, value in remaining.items():
        new_lines.append(f"{key}={value}\n")

    # Atomic write via temp file in the same directory.
    fd, tmp = tempfile.mkstemp(dir=env_path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(new_lines)
        Path(tmp).replace(env_path)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


app = create_app()
