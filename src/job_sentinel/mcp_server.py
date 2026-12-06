"""
mcp_server.py
─────────────
Job Sentinel as a set of tools any agent can call.

Everything here has been driven from a chat session by hand: start the API,
post to ``/api/apply/run/start``, read the status, answer whatever stopped a
tab. That works, but it is a procedure written down in a prompt, which means
it has to be re-explained to every session and it breaks quietly whenever a
route changes.

This is the same capability as tools. An agent can find postings, open them
in a real browser, see which questions have no stored answer, answer them
once so no later form asks again, and read back what went into each form.

What it deliberately does not expose
────────────────────────────────────

**There is no submit tool.** Not hidden, not guarded by a flag: absent. The
only path to sending an application is the button in a tab's own overlay,
which is a person at the machine clicking it after reading the form. An
agent that can submit is an agent that can send four hundred applications
because of a misread instruction, and no amount of prompt-level care makes
that recoverable.

For the same reason nothing here creates an account, types a password or a
verification code, or opens LinkedIn, whose terms forbid automated access.

Answers are the other thing worth being careful about. ``answer_question``
writes to the applicant's answer bank, where it will be used on every later
form, so it says plainly in its description that an answer must be true and
that an empty value records a deliberate blank rather than a guess.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver import MCPServer

from job_sentinel.core.runner import get_runner, is_refused

if TYPE_CHECKING:
    from job_sentinel.core.runner import ApplyRunner

__all__ = ["build_server", "main"]

INSTRUCTIONS = """\
Job Sentinel fills job application forms in a real browser on this machine.

The loop is: queue_postings or open_postings, then run_status. A tab that
hits a question with no stored answer stops and reports it. Answer it with
answer_question and the tab carries on, and no later form will ask again.

You cannot submit an application. That is the one thing reserved for the
person at the machine, who presses the button in the tab's own overlay after
reading the form. Say so plainly rather than looking for a way around it.

When answering a question, only ever give an answer that is true. An empty
value is a valid answer: it records that the question is deliberately left
for the applicant, which is the right outcome for anything posting-specific,
such as which office they want, or anything that would be a false statement
if invented, such as a salary figure or a skill they do not have.
"""

server = MCPServer(
    name="job-sentinel",
    title="Job Sentinel",
    instructions=INSTRUCTIONS,
)


def _runner() -> ApplyRunner:
    return get_runner()


def _dump(value: Any) -> str:
    """Tool results as pretty JSON, which is what a model reads best."""
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


# ── finding work to apply to ────────────────────────────────────────────────


@server.tool(
    title="List queued postings",
    description=(
        "Postings already screened and waiting to be filled, newest first. "
        "Listing sites are excluded: LinkedIn is never opened, and the rest "
        "are a sign-in wall in front of a form that lives on the employer's "
        "own board."
    ),
)
def queue_postings(limit: int = 25) -> str:
    """What is waiting in the tracker."""
    from job_sentinel.config.settings import get_settings
    from job_sentinel.core.models import ApplicationStage
    from job_sentinel.core.runner import is_aggregator
    from job_sentinel.db.repository import JobRepository

    repo = JobRepository(get_settings().db_path)
    try:
        # Over half the tracker is listing sites, so the pool has to be
        # much larger than the number asked for or the filter empties it.
        saved = repo.list_applications(
            stage=ApplicationStage.SAVED, limit=min(2000, max(50, limit * 20))
        )
    finally:
        repo.close()

    rows = [
        {"url": a.url, "title": a.title, "company": a.employer}
        for a in saved
        if a.url and not is_refused(a.url)
    ]
    rows.sort(key=lambda r: is_aggregator(r["url"]))
    return _dump({"count": len(rows[:limit]), "postings": rows[:limit]})


@server.tool(
    title="Which resume fits a posting",
    description=(
        "The resume variant the routing rules pick for a job title, and why. "
        "Worth checking before a run: a silently wrong variant is invisible "
        "once the application has gone."
    ),
)
def resume_for(title: str, description: str = "") -> str:
    """Route a posting to a resume."""
    from job_sentinel.profile import load_answers

    route = load_answers().route_resume(title, description)
    return _dump(
        {
            "file": route.file,
            "reason": route.reason,
            "matched": route.matched,
            "confident": route.confident,
        }
    )


# ── the run ─────────────────────────────────────────────────────────────────


@server.tool(
    title="Open postings and fill them",
    description=(
        "Open a real browser on this machine, one tab per posting, and fill "
        "each form from the answer bank. Attaches the routed resume. Stops a "
        "tab on any question it has no answer for rather than leaving a box "
        "empty. Nothing is submitted. Pass urls, or leave them out to take "
        "the next postings from the queue."
    ),
)
async def open_postings(urls: list[str] | None = None, limit: int = 5, tabs: int = 5) -> str:
    """Start or extend a filling run."""
    postings: list[dict[str, str]]
    if urls:
        refused = [u for u in urls if is_refused(u)]
        if refused:
            return _dump(
                {
                    "error": "these are not opened by this tool",
                    "urls": refused,
                    "why": (
                        "LinkedIn forbids automated access. The same posting is on the "
                        "employer's own board, which is where the application lives."
                    ),
                }
            )
        postings = [{"url": u, "title": "", "company": ""} for u in urls]
    else:
        listed = json.loads(queue_postings(limit=limit))
        postings = listed["postings"]
        if not postings:
            return _dump({"error": "nothing is queued"})

    try:
        return _dump(await _runner().start(postings, concurrency=tabs))
    except RuntimeError as exc:
        return _dump({"error": str(exc)})


@server.tool(
    title="How the run is going",
    description=(
        "Every open tab with what filled, what still needs a person, and "
        "what was refused. The questions list is the one that needs acting "
        "on: each entry is a tab stopped on a question with no stored answer."
    ),
)
def run_status() -> str:
    """Read the run."""
    return _dump(_runner().status())


@server.tool(
    title="Answer a question that stopped a tab",
    description=(
        "Store an answer and let every tab waiting on that question carry "
        "on. It is kept in the answer bank, so no later form asks again. "
        "Use the label exactly as run_status gives it; a reworded one will "
        "not match and the tab stays stopped. "
        "Only ever give an answer that is true. An empty value is valid and "
        "records that the question is deliberately left to the applicant, "
        "which is right for anything posting-specific or anything that "
        "would be invented. Put the reason in note when you do that."
    ),
)
async def answer_question(label: str, value: str, kind: str = "text", note: str = "") -> str:
    """Answer one blocked question."""
    try:
        return _dump(await _runner().answer(label, value, kind=kind, note=note))
    except RuntimeError as exc:
        return _dump({"error": str(exc)})


@server.tool(
    title="Fill a tab again",
    description=(
        "Re-read a tab and fill it again. Use after signing in to a board "
        "that hid its form behind an account, which is how every Workday "
        "tenant works."
    ),
)
async def rescan_tab(tab: str) -> str:
    """Re-run one tab."""
    try:
        return _dump(await _runner().rescan(tab))
    except LookupError as exc:
        return _dump({"error": str(exc)})


@server.tool(
    title="Give up on a posting",
    description="Close one tab and open the next queued posting in its place.",
)
async def skip_tab(tab: str) -> str:
    """Skip one posting."""
    try:
        return _dump(await _runner().skip(tab))
    except LookupError as exc:
        return _dump({"error": str(exc)})


@server.tool(
    title="Close the browser",
    description="End the run. Anything not submitted stays unsubmitted.",
)
async def stop_run() -> str:
    """Shut the browser down."""
    return _dump(await _runner().stop())


# ── the answer bank ─────────────────────────────────────────────────────────


@server.tool(
    title="Look up a stored answer",
    description=(
        "What the bank would answer for a form label, or nothing if it has "
        "no answer. Useful for checking a wording before a run rather than "
        "finding out mid-form."
    ),
)
def lookup_answer(label: str) -> str:
    """Resolve one label against the bank."""
    from job_sentinel.profile import load_answers

    bank = load_answers()
    field = bank.find(label)
    if field is None:
        return _dump({"label": label, "answer": None, "why": "nothing in the bank matches"})
    return _dump(
        {
            "label": label,
            "field_id": field.id,
            "answer": field.value,
            "alternatives": field.options,
            "left_to_the_applicant": bank.is_private(field.id) or not field.answerable,
            "note": field.note,
        }
    )


@server.tool(
    title="Questions nobody has answered yet",
    description=(
        "Form questions seen on real postings that the bank still cannot "
        "answer, most frequently asked first. This is the list worth working "
        "through: each one stops a tab every time it comes up."
    ),
)
def unanswered_questions(limit: int = 20) -> str:
    """The gap log, ranked."""
    from job_sentinel.profile import load_gaps

    ranked = load_gaps().ranked()[: max(1, limit)]
    return _dump(
        [
            {
                "label": g.label,
                "kind": g.kind.value,
                "options": g.options,
                "asked_by": g.seen,
                "needs_writing": g.is_free_text,
            }
            for g in ranked
        ]
    )


# ── what actually happened ──────────────────────────────────────────────────


@server.tool(
    title="What the filler put in each form",
    description=(
        "Per-posting record of what was filled, what was left, and which "
        "resume went with it. worst_fields is the actionable part: a label "
        "that keeps refusing a value means an adapter or a stored wording is "
        "wrong, not that an answer is missing."
    ),
)
def application_receipts(limit: int = 10, failures_only: bool = False) -> str:
    """Read the receipt log."""
    from job_sentinel.core.receipts import load_receipts, summarise

    log = load_receipts()
    rows = log.failures() if failures_only else log.receipts
    return _dump(
        {
            "totals": summarise(log.receipts),
            "worst_fields": [{"label": lbl, "failed": n} for lbl, n in log.worst_fields(5)],
            "receipts": [
                {
                    "company": r.company,
                    "title": r.title,
                    "url": r.url,
                    "ats": r.ats,
                    "resume": r.resume,
                    "counts": r.counts,
                    "submitted": r.submitted,
                }
                for r in rows[: max(1, limit)]
            ],
        }
    )


def build_server() -> MCPServer:
    """The configured server, for tests and for embedding."""
    return server


def main() -> None:
    """Run over stdio, which is how an MCP client starts a local server."""
    server.run()


if __name__ == "__main__":
    main()
