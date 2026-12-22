"""
core/runner.py
──────────────
One headed browser, several application tabs, driven from outside.

The Chrome extension put the controls in a panel inside Chrome, which means
the person running the queue has to be the person at the keyboard. That is the
wrong shape for the way this is actually used: the run is decided somewhere
else, and the only thing that needs a human at the machine is the submit
click.

So the browser lives here instead. A single headed Chromium, started by the
API, holding a few application tabs. Everything about it is controllable over
HTTP, and a tab that gets stuck on a question nobody has answered yet stops
and says so rather than guessing.

Why Playwright rather than the extension
────────────────────────────────────────

Playwright's clicks and keystrokes go through the browser's own input
pipeline, so they arrive as trusted events. That matters more than it sounds.
Greenhouse and Ashby dropdowns, Workday's menus and every file picker respond
to a trusted click and ignore, or half-honour, a dispatched one. The extension
had to detect those and hand them back to the applicant; here they work.

It also sidesteps the content security policy problem. An employer's page
forbids talking to localhost, so an extension content script cannot reach the
answer bank and the worker has to proxy every lookup. Nothing injected here
needs the network at all: resolving happens in this process, and only finished
values cross into the page.

Why async
─────────

Playwright's synchronous API refuses to run anywhere near an asyncio loop,
including on a worker thread of a process that has one, which FastAPI does.
That is not a detail to design around: it means the browser belongs **on** the
event loop rather than beside it. A single lock serialises commands, so two
callers can never fill the same tab at once, which would be a race with
somebody's job application in it.

Three rules it keeps
────────────────────

* **It never submits by itself.** :meth:`ApplyRunner.submit` is reachable only
  from a person clicking the button in a tab's own overlay. No API route
  exposes it, and nothing calls it on a timer or in a loop.
* **A question with no answer stops its tab.** The tab goes to ``blocked``
  with the question attached, and waits. Filling the rest of a form and
  leaving one box empty is how an application goes out half finished.
* **The browser profile persists.** Signing in to a Workday tenant once should
  not have to happen again next week, so the context is a persistent one under
  ``data/browser-profile``.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from playwright.async_api import BrowserContext, Page

__all__ = [
    "DEFAULT_CONCURRENCY",
    "MAX_CONCURRENCY",
    "PROFILE_DIR",
    "ApplyRunner",
    "TabState",
    "clamp_concurrency",
    "get_runner",
]

#: Five live ATS pages is what fits on a screen and in memory at once. Each
#: one is a real page running its own scripts, not a fetched document.
DEFAULT_CONCURRENCY = 5
MAX_CONCURRENCY = 10

#: Where the signed-in browser profile lives, so a tenant logged into today is
#: still logged into next week.
_REPO_ROOT = Path(__file__).resolve().parents[3]
PROFILE_DIR = _REPO_ROOT / "data" / "browser-profile"

#: The filler, in load order. The generic adapter registers last so a real one
#: always wins.
_FILL_DIR = _REPO_ROOT / "extension" / "fill"
_FILL_SCRIPTS = (
    "dom.js",
    "registry.js",
    "adapters/workday.js",
    "adapters/greenhouse.js",
    "adapters/lever.js",
    "adapters/ashby.js",
    "adapters/generic.js",
    "overlay.js",
    "claude.js",
)

_PAGE_TIMEOUT = 60_000

#: A load within this many seconds of a finished fill was this runner's own
#: doing, not the applicant reloading the page.
_SELF_NAVIGATION = 6.0

#: Hosts this runner will not drive, whatever is queued against them.
#:
#: LinkedIn is here because its terms forbid automated access and because
#: the account is a real professional identity that a restriction would cost
#: far more than an application is worth. The posting is always reachable on
#: the employer's own board, which is where the application belongs anyway.
REFUSED_HOSTS = ("linkedin.com",)

#: Hosts that list jobs rather than take applications. Opening one is not
#: wrong, it is just a sign-in wall in front of a form that lives somewhere
#: else, so a run works through the direct boards first.
AGGREGATOR_HOSTS = (
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "simplyhired.com",
    "monster.com",
    "dice.com",
)


def host_of(url: str) -> str:
    """The hostname of *url*, lower-cased, or empty."""
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "").lower()


def is_refused(url: str) -> bool:
    """True when this runner must not open *url* at all."""
    host = host_of(url)
    return any(host == h or host.endswith("." + h) for h in REFUSED_HOSTS)


def is_aggregator(url: str) -> bool:
    """True when *url* is a listing site rather than an application form."""
    host = host_of(url)
    return any(host == h or host.endswith("." + h) for h in AGGREGATOR_HOSTS)


def clamp_concurrency(asked: int | None) -> int:
    """How many tabs may be open at once.

    Zero or nothing means "use the default" rather than "open none", because
    a caller omitting the field wants the sensible number, not a stalled run.
    The ceiling is not a throughput dial: each tab is a live page running an
    employer's own scripts.
    """
    if not asked or asked < 1:
        return DEFAULT_CONCURRENCY
    return min(int(asked), MAX_CONCURRENCY)


#: The furniture a job board puts around a posting: a keyword box, a location
#: box, a job-alert frequency, a language picker. Controls, all of them, and
#: none of them part of an application.
JOB_BOARD_CHROME = re.compile(
    r"search by|keyword|display language|select how often|receive an alert|job alert|"
    r"sort by|results per page|locationsearch|frequency|cookie|newsletter|subscribe|"
    r"search jobs|refine",
    re.I,
)

#: A form that takes an application asks who is applying.
_IDENTITY_LABEL = re.compile(
    r"first name|last name|full name|e-?mail|resume|\bcv\b|phone|linkedin",
    re.I,
)

#: How many unrecognised controls it takes to believe a page is a form when
#: nothing on it asks who you are.
_FORM_FIELD_FLOOR = 6


def form_fields(fields: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The scanned controls that belong to the form, not to the site around it."""
    kept = []
    for item in fields:
        label = str(item.get("label") or "").strip()
        if label and not JOB_BOARD_CHROME.search(label):
            kept.append(item)
    return kept


def has_application_form(fields: Sequence[dict[str, Any]]) -> bool:
    """Whether a scan found an application form rather than a job board.

    PACCAR's posting page carries a keyword box, a location box and a
    job-alert frequency, so counting controls says "form" and the runner
    stops looking for the Apply button. It did exactly that on 2026-12-17 and
    reported ``locationsearch`` and ``frequency`` as the questions on a
    PACCAR application. GreenLancer went the same way: its Rippling form is
    one click past the advert, and the advert's own language picker was
    enough to keep the run from ever clicking.

    A form asks who is applying, or it asks a great many questions. Three
    widgets in a site header are neither.
    """
    real = form_fields(fields)
    if any(_IDENTITY_LABEL.search(str(item.get("label") or "")) for item in real):
        return True
    return len(real) >= _FORM_FIELD_FLOOR


#: Longer than any real option on a radio or a checkbox.
_MAX_CHOICE = 120


def _fits_a_choice(candidates: Sequence[str | None]) -> bool:
    """Could any of these be the text of a tick box or a radio choice?

    An email address, a URL or a paragraph is not. The bank matches on
    wording, so a marketing opt-in reading "Email me about similar jobs"
    matched the stored email address, and without this the run would have
    tried to put it in a checkbox.
    """
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text or len(text) > _MAX_CHOICE:
            continue
        if "@" in text or text.startswith(("http://", "https://")):
            continue
        return True
    return False


def _same_value(got: str, want: str) -> bool:
    """Did the control keep what we asked for, allowing for reformatting?

    Letters and digits only. A form that rewrites punctuation has still taken
    the answer; one holding a prefix of it has not, which is the case that
    matters, because a truncated city looks filled and is wrong.
    """
    bare = "".join(c for c in got.lower() if c.isalnum())
    wanted = "".join(c for c in want.lower() if c.isalnum())
    if not bare:
        return False
    if bare == wanted:
        return True
    # A phone field that dropped the country code holds the same number.
    # Digits only, and long enough that this cannot match a short answer by
    # accident, so "No" never counts as "Yes, no".
    if bare.isdigit() and wanted.isdigit() and min(len(bare), len(wanted)) >= 7:
        return bare.endswith(wanted) or wanted.endswith(bare)
    return False


class TabState(StrEnum):
    """Where one application has got to."""

    OPENING = "opening"
    SCANNING = "scanning"
    FILLED = "filled"
    #: Something on this form has no stored answer. The tab is waiting.
    BLOCKED = "blocked"
    #: Filled, but something still needs a human before it can go.
    NEEDS_YOU = "needs_you"
    SUBMITTED = "submitted"
    FAILED = "failed"


@dataclass
class Question:
    """A question the bank could not answer, as the form worded it."""

    label: str
    kind: str = "text"
    options: list[str] = field(default_factory=list)
    index: int = -1


@dataclass
class Tab:
    """One posting, its page, and what the run has done to it."""

    id: str
    url: str
    title: str = ""
    company: str = ""
    state: TabState = TabState.OPENING
    adapter: str = ""
    filled: list[dict[str, str]] = field(default_factory=list)
    needs_you: list[dict[str, str]] = field(default_factory=list)
    not_filled: list[dict[str, str]] = field(default_factory=list)
    #: Questions with no stored answer. While this is non-empty the tab is
    #: blocked and nothing further is typed into it.
    questions: list[Question] = field(default_factory=list)
    resume: str = ""
    resume_reason: str = ""
    note: str = ""
    updated: float = field(default_factory=time.time)
    #: The page the last fill actually read. A load that lands somewhere
    #: else is a new form, however recently the last one was filled.
    scanned_url: str = ""

    def summary(self) -> dict[str, Any]:
        """What the caller sees. Values included: it is the caller's own data."""
        return {
            "id": self.id,
            "url": self.url,
            "title": self.title,
            "company": self.company,
            "state": self.state.value,
            "adapter": self.adapter,
            "counts": {
                "filled": len(self.filled),
                "needs_you": len(self.needs_you),
                "not_filled": len(self.not_filled),
            },
            "filled": self.filled,
            "needs_you": self.needs_you,
            "not_filled": self.not_filled,
            "questions": [
                {"label": q.label, "kind": q.kind, "options": q.options} for q in self.questions
            ],
            "resume": self.resume,
            "resume_reason": self.resume_reason,
            "note": self.note,
        }


class ApplyRunner:
    """The browser, and the only thing allowed to touch it."""

    def __init__(
        self,
        *,
        answers_path: Path | None = None,
        gaps_path: Path | None = None,
        receipts_path: Path | None = None,
        profile_dir: Path | None = None,
        headless: bool = False,
    ) -> None:
        self._answers_path = answers_path
        self._gaps_path = gaps_path
        self._receipts_path = receipts_path
        self._profile_dir = profile_dir or PROFILE_DIR
        self._headless = headless

        self._pw: Any = None
        self._context: BrowserContext | None = None
        self._lock = asyncio.Lock()

        self.tabs: dict[str, Tab] = {}
        self._pages: dict[str, Page] = {}
        self._pending: list[dict[str, str]] = []
        self.concurrency = DEFAULT_CONCURRENCY
        # Held so the event loop cannot drop a refill that is still running.
        self._refills: set[asyncio.Task[None]] = set()

    # ── lifecycle ─────────────────────────────────────────────────────────

    @property
    def alive(self) -> bool:
        """True when a browser is open."""
        return self._context is not None

    @staticmethod
    def _launch_hint(detail: str) -> str:
        """Turn Playwright's launch failures into something actionable."""
        if "Executable doesn" in detail:
            return "Chromium is not installed. Run: python -m playwright install chromium"
        if "existing browser session" in detail or "already in use" in detail:
            return (
                "The browser profile is locked by a Chromium that is still running. "
                "Close that window, or stop the run and start it again."
            )
        return f"the browser would not start: {detail}"

    @staticmethod
    def _fill_bundle() -> str:
        """The filler's own scripts, concatenated in load order."""
        parts = [(_FILL_DIR / name).read_text(encoding="utf-8") for name in _FILL_SCRIPTS]
        return "\n;\n".join(parts)

    async def _ensure_browser(self) -> BrowserContext:
        if self._context is not None:
            return self._context
        from playwright.async_api import async_playwright

        self._profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        try:
            context = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                headless=self._headless,
                viewport=None,
                args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
            )
        except Exception as exc:
            await self._pw.stop()
            self._pw = None
            raise RuntimeError(self._launch_hint(str(exc))) from exc

        # Injected before any of the page's own scripts, so the filler is
        # there whatever the page does to the document afterwards. This is
        # also why no content security policy can keep it out.
        await context.add_init_script(script=self._fill_bundle())
        # Closing the window is how a person ends a run, so the next start
        # has to launch a browser rather than talk to a dead one.
        context.on("close", lambda _c: self._forget_browser())
        typed: BrowserContext = context
        self._context = typed
        logger.info("Apply runner: browser up | profile={}", self._profile_dir)
        return typed

    def _forget_browser(self) -> None:
        """The browser went away without us closing it."""
        self._context = None
        self._pages.clear()
        logger.info("Apply runner: the browser window was closed")

    async def stop(self) -> dict[str, Any]:
        """Close the browser. Anything unsubmitted stays unsubmitted."""
        async with self._lock:
            context, self._context = self._context, None
            pw, self._pw = self._pw, None
            self.tabs.clear()
            self._pages.clear()
            self._pending.clear()
        if context is not None:
            try:
                await context.close()
            except Exception:
                logger.debug("Apply runner: context was already closed")
        if pw is not None:
            await pw.stop()
        logger.info("Apply runner: browser down")
        return {"stopped": context is not None}

    # ── the run ───────────────────────────────────────────────────────────

    async def start(
        self,
        postings: Iterable[dict[str, str]],
        concurrency: int | None = None,
    ) -> dict[str, Any]:
        """Open the browser if needed and begin working through *postings*."""
        self.concurrency = clamp_concurrency(concurrency)
        fresh = [p for p in postings if p.get("url")]
        async with self._lock:
            await self._ensure_browser()
            known = {t.url for t in self.tabs.values()} | {p["url"] for p in self._pending}
            self._pending.extend(p for p in fresh if p["url"] not in known)
            await self._pump()
        return self.status()

    def status(self) -> dict[str, Any]:
        """Everything about the run. Reads state only, so it never blocks."""
        tabs = [
            # Whether the page is still there, so a caller knows which tabs
            # can be reopened rather than having to read the note.
            {**t.summary(), "page_open": tab_id in self._pages}
            for tab_id, t in self.tabs.items()
        ]
        blocked = [t for t in tabs if t["state"] == TabState.BLOCKED.value]
        return {
            "alive": self.alive,
            "concurrency": self.concurrency,
            "waiting": len(self._pending),
            "open": len(tabs),
            "blocked": len(blocked),
            "ready_to_submit": sum(1 for t in tabs if t["state"] == TabState.FILLED.value),
            "submitted": sum(1 for t in tabs if t["state"] == TabState.SUBMITTED.value),
            "tabs": tabs,
            # Lifted out because this is the list that needs a reply before
            # the run can finish.
            "questions": [
                {"tab": t["id"], "title": t["title"], "url": t["url"], **q}
                for t in blocked
                for q in t["questions"]
            ],
        }

    def _free_slots(self) -> int:
        # A tab with no page is not using a slot, whatever its state says. A
        # closed one held its slot for ever before this, and a run of five
        # stalled at four the first time the applicant closed a window.
        busy = sum(
            1
            for tab_id, t in self.tabs.items()
            if t.state not in {TabState.SUBMITTED, TabState.FAILED} and tab_id in self._pages
        )
        return max(0, self.concurrency - busy)

    async def _pump(self) -> None:
        """Open tabs up to the limit, and fill each one."""
        while self._free_slots() > 0 and self._pending:
            posting = self._pending.pop(0)
            tab = Tab(
                id=uuid.uuid4().hex[:8],
                url=posting["url"],
                title=posting.get("title", ""),
                company=posting.get("company", ""),
            )
            self.tabs[tab.id] = tab
            if is_refused(tab.url):
                tab.state = TabState.FAILED
                tab.note = (
                    f"{host_of(tab.url)} is not driven by this tool. Find the same posting "
                    "on the employer's own careers page and queue that instead."
                )
                continue
            try:
                await self._open(tab)
            except Exception as exc:
                tab.state = TabState.FAILED
                tab.note = str(exc)
                logger.warning("Apply runner: could not open {} | {}", tab.url, exc)

    async def _refill(self) -> None:
        async with self._lock:
            await self._pump()

    def _spawn(self, coro: Any) -> None:
        """Run something in the background and keep a reference to it."""
        task = asyncio.create_task(coro)
        self._refills.add(task)
        task.add_done_callback(self._refills.discard)

    def _after_navigation(self, tab_id: str) -> None:
        self._spawn(self._revisit(tab_id))

    def _after_close(self, tab_id: str) -> None:
        self._spawn(self._closed(tab_id))

    async def _revisit(self, tab_id: str) -> None:
        """Fill a tab again after the page under it changed.

        Fires on every load, which includes the ones this runner caused, so
        it waits for the lock and then checks whether a fill has just
        finished. Anything within :data:`_SELF_NAVIGATION` seconds was ours.
        """
        await asyncio.sleep(1.5)
        async with self._lock:
            tab = self.tabs.get(tab_id)
            page = self._pages.get(tab_id)
            if tab is None or page is None or page.is_closed():
                return
            if tab.state in {TabState.SUBMITTED, TabState.FAILED}:
                return
            # A hop to another host is a different form, so it is filled
            # again however recently the last one finished. PACCAR's advert
            # hands off to SuccessFactors and the debounce alone swallowed
            # it, leaving the tab reporting the advert's empty scan.
            if page.url == tab.scanned_url and time.time() - tab.updated < _SELF_NAVIGATION:
                return
            logger.info("Apply runner: page changed under {}, filling again", tab_id)
            try:
                await self._dismiss_banner(page)
                await self._reach_form(page)
                await self._fill(tab)
            except Exception as exc:
                tab.note = f"could not fill this page again: {exc}"
                logger.warning("Apply runner: refill failed for {} | {}", tab_id, exc)

    async def _closed(self, tab_id: str) -> None:
        """Note that the applicant closed a tab, and free its slot.

        The tab is kept rather than dropped, so its posting is still in the
        run and :meth:`reopen` can put it back. A submitted one is left
        alone: closing the tab after submitting is the normal way to finish.
        """
        async with self._lock:
            tab = self.tabs.get(tab_id)
            self._pages.pop(tab_id, None)
            if tab is None or tab.state in {TabState.SUBMITTED, TabState.FAILED}:
                return
            tab.state = TabState.NEEDS_YOU
            tab.note = "you closed this tab. Reopen it to fill the form again."
            tab.updated = time.time()
            await self._pump()

    async def reopen(self, tab_id: str) -> dict[str, Any]:
        """Open a closed tab's posting again and fill it from scratch.

        Nothing typed into the old page survives a close, so this is a fresh
        pass over the form rather than a restoration of one.
        """
        async with self._lock:
            tab = self.tabs.get(tab_id)
            if tab is None:
                msg = f"no tab {tab_id}"
                raise LookupError(msg)
            old = self._pages.pop(tab_id, None)
            if old is not None and not old.is_closed():
                await old.close()
            tab.state = TabState.OPENING
            tab.note = ""
            tab.filled, tab.needs_you, tab.not_filled, tab.questions = [], [], [], []
            try:
                await self._open(tab)
            except Exception as exc:
                tab.state = TabState.FAILED
                tab.note = str(exc)
                logger.warning("Apply runner: could not reopen {} | {}", tab.url, exc)
            return tab.summary()

    async def _open(self, tab: Tab) -> None:
        context = await self._ensure_browser()
        page = await context.new_page()
        self._pages[tab.id] = page
        await self._wire(tab.id, page)
        await page.goto(tab.url, wait_until="domcontentloaded", timeout=_PAGE_TIMEOUT)
        await page.wait_for_timeout(1500)
        if not tab.title:
            tab.title = await page.title()
        await self._dismiss_banner(page)
        await self._reach_form(page)
        try:
            await self._fill(tab)
        except Exception as exc:
            # A page that navigates under the scan takes the whole fill down
            # with it, and PACCAR's advert hands off to SuccessFactors
            # exactly while the form is being read. One retry, once the hop
            # has landed, rather than a tab that failed on a race.
            logger.info("Apply runner: {} moved under the scan, trying again | {}", tab.id, exc)
            await page.wait_for_timeout(2500)
            await self._reach_form(page)
            await self._fill(tab)

    async def _wire(self, tab_id: str, page: Page) -> None:
        """Give one page its bindings and its listeners.

        Separate from :meth:`_open` because reopening a tab the applicant
        closed has to rebuild all of this on the new page, and a page without
        the bindings has an overlay whose buttons do nothing.
        """
        # The overlay's Submit button calls straight back into this process.
        # Nothing else can reach submit, which is what keeps that click a
        # human one.

        async def _submit_binding(_source: Any) -> dict[str, Any]:
            return await self.submit(tab_id)

        async def _recheck_binding(_source: Any) -> dict[str, Any]:
            return await self.recheck(tab_id)

        async def _rescan_binding(_source: Any) -> dict[str, Any]:
            # After signing in, which is how every Workday tenant gates its
            # form. The page is different now, so this is a full rescan
            # rather than the read-only recheck.
            return await self.rescan(tab_id)

        async def _next_binding(_source: Any) -> dict[str, Any]:
            return await self.next_step(tab_id)

        await page.expose_binding("__jsSubmit", _submit_binding)
        # Typing the two or three fields only a human can answer has to lead
        # somewhere. Without this the Submit button stays disabled for ever
        # and the filled form is stranded.
        await page.expose_binding("__jsRecheck", _recheck_binding)
        await page.expose_binding("__jsRescan", _rescan_binding)
        await page.expose_binding("__jsNext", _next_binding)

        # A reload wipes the overlay and every value in the form, and the
        # applicant reloads a lot: a form that half loaded, a page that
        # wanted a sign-in, a step that hung. Before this the tab came back
        # blank with a stale "filled 24" in the status, which reads as done.
        page.on("load", lambda _p: self._after_navigation(tab_id))
        # A closed tab used to hold its slot for ever, so the run stalled
        # with four tabs open and a queue that would not advance.
        page.on("close", lambda _p: self._after_close(tab_id))

    @staticmethod
    async def _dismiss_banner(page: Page) -> None:
        """Clear a cookie banner out of the way, declining what it offers.

        Not politeness. A banner covers the bottom third of the page, and
        anything behind it cannot be clicked, which is how a trusted click
        lands on the banner instead of the control it was aimed at.

        It takes the most privacy-preserving choice on offer and does not
        accept anything if the only button is Accept, because agreeing to
        tracking is not part of filling in a job application.
        """
        try:
            spot = await page.evaluate(_DECLINE_COOKIES_JS)
        except Exception as exc:
            logger.debug("Apply runner: could not read the banner | {}", exc)
            return
        if not spot:
            return
        await ApplyRunner._click_at(page, spot["x"], spot["y"])
        await page.wait_for_timeout(600)
        logger.debug("Apply runner: dismissed a banner with {}", spot["text"])

    @staticmethod
    async def _click_at(page: Page, x: float, y: float) -> None:
        """Click a point with nothing of ours in the way.

        Whatever sits under the mouse at those coordinates takes the click,
        and the panel covers the bottom-right corner of every page it is on.
        A submit button down there got the panel instead, which looks from
        the outside exactly like a button that does nothing.
        """
        await page.evaluate(_HIDE_OVERLAY_JS, True)
        try:
            await page.mouse.click(x, y)
        finally:
            await page.evaluate(_HIDE_OVERLAY_JS, False)

    @staticmethod
    async def _settle(page: Page) -> None:
        """Close anything the filling pass left hanging open.

        A date field opens a calendar, and it stays open over the form until
        something dismisses it. The applicant is then reading their
        application through a picker covering half of it.
        """
        try:
            await page.keyboard.press("Escape")
            await page.evaluate("() => document.activeElement && document.activeElement.blur()")
            await page.wait_for_timeout(200)
        except Exception as exc:
            logger.debug("Apply runner: could not settle the page | {}", exc)

    async def _reach_form(self, page: Page) -> None:
        """Get from a job description to the application form.

        A tracker stores the posting's URL, which on Lever and most Workday
        tenants is the advert, not the form. Without this the scan finds no
        fields and the tab reports an empty form rather than an unopened one.

        Two ways, cheapest first: the ``/apply`` page Lever and Ashby serve,
        then an Apply button clicked for real.
        """
        if await self._on_a_form(page):
            return
        if await page.evaluate(_CAPTCHA_JS):
            # Clicking around behind a challenge achieves nothing, and the
            # challenge is his to clear.
            return

        url = page.url.split("?")[0].rstrip("/")
        if not url.endswith("/apply"):
            try:
                await page.goto(f"{url}/apply", wait_until="domcontentloaded", timeout=30_000)
                await page.wait_for_timeout(1200)
                if await self._on_a_form(page):
                    return
                await page.go_back(wait_until="domcontentloaded", timeout=30_000)
                await page.wait_for_timeout(800)
            except Exception as exc:
                logger.debug("Apply runner: no /apply page | {}", exc)

        # More than one hop. Workday answers Apply with a chooser offering
        # Autofill with Resume, Apply Manually and Apply With LinkedIn, so
        # the form is two clicks away, not one.
        for _ in range(3):
            spot = await page.evaluate(_APPLY_BUTTON_JS)
            if not spot:
                return
            await self._click_at(page, spot["x"], spot["y"])
            await page.wait_for_timeout(2200)
            if await self._on_a_form(page):
                return

    @staticmethod
    async def _on_a_form(page: Page) -> bool:
        """Is an application form on screen, as opposed to a job board?"""
        try:
            scan = await page.evaluate("() => window.__jsFill.labels()")
        except Exception as exc:
            logger.debug("Apply runner: could not scan for a form | {}", exc)
            return False
        return has_application_form(scan.get("fields") or [])

    async def _fill(self, tab: Tab) -> None:
        """Scan the form, answer what we can, stop on what we cannot.

        Stamping the tab on the way out is what tells a ``load`` listener
        that the navigation it just saw was this runner's own.
        """
        page = self._pages.get(tab.id)
        try:
            await self._fill_once(tab)
        finally:
            tab.updated = time.time()
            if page is not None and not page.is_closed():
                tab.scanned_url = page.url

    async def _fill_once(self, tab: Tab) -> None:
        from job_sentinel.profile import load_answers

        page = self._pages[tab.id]
        tab.state = TabState.SCANNING
        tab.filled, tab.needs_you, tab.not_filled, tab.questions = [], [], [], []

        scan = await page.evaluate("() => window.__jsFill.labels()")
        tab.adapter = scan.get("adapter", "")
        if scan.get("review"):
            tab.state = TabState.NEEDS_YOU
            tab.note = "this is the review step, read it and submit it yourself"
            await self._paint(tab)
            return

        # The form's own controls only. A posting page's keyword box is a
        # control like any other and the bank has an answer for it, which is
        # how a search box came to hold a phone number.
        fields = form_fields(scan.get("fields") or [])
        on_a_form = has_application_form(fields)
        gate = str(await page.evaluate(_SIGN_IN_JS) or "")
        if not on_a_form and not gate:
            # Only when there is nothing to fill. Greenhouse embeds a
            # Cloudflare challenge in every one of its forms, and treating
            # that as a wall stopped the Bandwidth application dead on a
            # form that was filling perfectly well the day before.
            gate = str(await page.evaluate(_CAPTCHA_JS) or "")
        if gate or not on_a_form:
            # Every Workday tenant puts its form behind an account. Creating
            # one, and typing the password, stays with the applicant: this
            # says so plainly and waits, rather than reporting an empty form
            # and sending them hunting for fields that are not there.
            tab.state = TabState.NEEDS_YOU
            tab.note = (
                f"this page wants you to {gate} first. Do it in this tab, "
                "then press the button below and the form will fill."
                if gate
                else "no form on this page yet. Open the application step, then press the button."
            )
            tab.needs_you.append({"label": "The application form", "why": tab.note})
            await self._paint(tab)
            return

        bank = load_answers(self._answers_path)
        plan: list[dict[str, Any]] = []
        # Workday repeats "Job Title" verbatim for every job it wants, so the
        # wording alone cannot say which one is being asked for. Counting the
        # occurrences in this one scan is the only thing that can.
        occurrences: dict[str, int] = {}

        for item in fields:
            label = item.get("label", "")
            seen = occurrences[label] = occurrences.get(label, 0) + 1
            stored = bank.find_repeated(label, seen)
            if stored is None:
                tab.questions.append(
                    Question(
                        label=label,
                        kind=item.get("kind", "text"),
                        options=item.get("options") or [],
                        index=item.get("i", -1),
                    )
                )
                continue
            if bank.is_private(stored.id) or not stored.answerable:
                tab.needs_you.append(
                    {"label": label, "why": stored.note or "you answer this one yourself"}
                )
                continue
            candidates = [stored.value, *[o for o in stored.options if o != stored.value]]
            control = str(item.get("kind") or "text")
            if control in {"radio", "checkbox"} and not _fits_a_choice(candidates):
                # A tick box takes a choice, not prose. "Email me about
                # similar jobs" matched the stored email address and was
                # about to aim it at a checkbox.
                tab.needs_you.append(
                    {"label": label, "why": "the stored answer is not one of these choices"}
                )
                continue
            plan.append({"i": item["i"], "label": label, "candidates": candidates})

        self._record_gaps(tab)

        # Anything typed now would go into a form that is leaving incomplete,
        # so the tab waits instead.
        if tab.questions:
            tab.state = TabState.BLOCKED
            tab.note = f"{len(tab.questions)} question(s) have no stored answer"
            await self._paint(tab)
            return

        results = await page.evaluate("(plan) => window.__jsFill.apply(plan)", plan)
        by_index = {p["i"]: p for p in plan}
        for row in results.get("results", []):
            entry = by_index.get(row.get("i"), {})
            label = row.get("label") or entry.get("label", "")
            if row.get("ok"):
                tab.filled.append({"label": label, "value": str(row.get("value") or "")})
                continue
            reason = str(row.get("reason") or "not filled")
            # The control already holds something. On a form the browser
            # remembered, or a posting opened twice, that something is
            # usually the answer we were about to type, and calling it a
            # refusal makes a correct form look broken.
            if "already filled" in reason:
                kept = str(await page.evaluate(_TYPED_VALUE_JS, row.get("i", -1)) or "")
                wants = entry.get("candidates", [])
                if kept and any(_same_value(kept, w) for w in wants):
                    tab.filled.append({"label": label, "value": kept})
                else:
                    tab.needs_you.append(
                        {
                            "label": label,
                            "why": f"already holds {kept or 'something'}, not what we store",
                        }
                    )
                continue

            # A control that wants a trusted gesture is exactly what this
            # runner can give it, unlike the extension. Two cases reach here:
            # an adapter that recognised a custom dropdown and said so, and a
            # plain-looking text box that silently reverted what was typed,
            # which on Lever is how its location autocomplete behaves.
            retry = ("real click", "gesture", "rejected the value", "no option reads")
            if any(token in reason for token in retry):
                landed = await self._click_through(
                    page, row.get("i", -1), entry.get("candidates", [])
                )
                if landed:
                    tab.filled.append({"label": label, "value": landed})
                    continue
                reason = "typing it for real did not take either"
            tab.not_filled.append({"label": label, "why": reason})

        await self._settle(page)
        await self._attach_resume(tab)
        self._write_receipt(tab)

        tab.state = TabState.FILLED if not (tab.needs_you or tab.not_filled) else TabState.NEEDS_YOU
        tab.note = "" if tab.state is TabState.FILLED else "some fields still need you"
        await self._paint(tab)

    async def _click_through(self, page: Page, index: int, candidates: list[str]) -> str | None:
        """Finish a control with real mouse and keyboard input.

        This is the thing the extension could not do. The page says where the
        control is, the mouse goes there, and the input arrives trusted.

        Two kinds of control end up here. A custom dropdown, which needs an
        option clicked, and a plain-looking text box that reverted a scripted
        value, which on Lever is how its location autocomplete behaves. The
        same sequence handles both: type it, take an offered option if one
        fits, otherwise check what the control actually kept.

        Returns what landed, or None. Never a partial value: a half-typed
        city left in a box is worse than an empty one, because it goes out
        looking filled.
        """
        if index < 0 or not candidates:
            return None
        box = await page.evaluate("(i) => window.__jsFill.locate(i)", index)
        if not box:
            return None
        await self._click_at(page, box["x"], box["y"])
        await page.wait_for_timeout(400)

        for want in candidates:
            landed = await self._pick_option(page, want)
            if landed:
                return landed

            # Type the whole answer. Typing a prefix was how a location field
            # ended up holding "Richardson, Texas, U".
            await self._clear(page, index)
            await page.keyboard.type(want, delay=18)
            await page.wait_for_timeout(700)

            landed = await self._pick_option(page, want)
            if landed:
                return landed

            kept = str(await page.evaluate(_TYPED_VALUE_JS, index) or "")
            if kept and _same_value(kept, want):
                return kept
            await self._clear(page, index)

        await page.keyboard.press("Escape")
        return None

    @staticmethod
    async def _clear(page: Page, index: int) -> None:
        """Empty one control, so nothing half-typed is left behind.

        Scoped to the control on purpose. Pressing Control+A goes to
        whatever has focus, and when a custom widget has moved focus off the
        input that is the whole document: the page ends up selected end to
        end, which is both alarming to look at and a Delete away from
        something worse.
        """
        await page.evaluate(_CLEAR_JS, index)
        await page.wait_for_timeout(120)

    @staticmethod
    async def _pick_option(page: Page, want: str) -> str | None:
        """Click the open option matching *want*, if one is showing."""
        needle = want.strip().lower()
        if not needle:
            return None
        for option in await page.evaluate("() => window.__jsFill.openOptions()"):
            text = str(option.get("text", "")).strip()
            low = text.lower()
            if low == needle or low.startswith(needle):
                await ApplyRunner._click_at(page, option["x"], option["y"])
                await page.wait_for_timeout(350)
                return text
        return None

    async def _attach_resume(self, tab: Tab) -> None:
        """Put the routed resume in the resume slot, with a real file set."""
        from job_sentinel.profile import load_answers

        bank = load_answers(self._answers_path)
        route = bank.route_resume(tab.title, "")
        if not route.file or not bank.resume_root:
            tab.needs_you.append({"label": "Resume", "why": route.reason or "no resume routed"})
            return
        path = (Path(bank.resume_root).expanduser() / route.file).resolve()
        if not path.is_file():
            tab.needs_you.append({"label": "Resume", "why": f"{route.file} is not on disk"})
            return

        page = self._pages[tab.id]
        slot = await page.evaluate(
            "() => { const u = window.__jsFill.resumeUpload(window.__jsFill.findUploads());"
            " return u ? { label: u.label, id: u.input.id || '', name: u.input.name || '' }"
            " : null; }"
        )
        if not slot:
            # Every upload is taken. If one already holds this resume the
            # application is in the state we wanted, not a failed one.
            attached = await page.evaluate(_ATTACHED_RESUME_JS)
            if attached and attached.get("name") == path.name:
                tab.resume = path.name
                tab.resume_reason = route.reason
                tab.filled.append({"label": attached["label"], "value": path.name})
            elif attached:
                tab.needs_you.append(
                    {
                        "label": attached["label"],
                        "why": f"already holds {attached['name']}, not the routed {path.name}",
                    }
                )
            else:
                # Not his to do, so not a row in "needs you". A form whose
                # resume step comes later has no upload here, and listing
                # one anyway left a row nothing could ever clear: the tab
                # could not reach "filled", so the panel never offered
                # Submit and the button stayed on "check again" for ever.
                tab.resume_reason = "no resume field on this page"
                logger.info("Apply runner: {} has no resume field", tab.id)
            return
        try:
            if slot["id"]:
                locator = page.locator(f"#{slot['id']}")
            elif slot["name"]:
                locator = page.locator(f"input[type=file][name='{slot['name']}']")
            else:
                locator = page.locator("input[type=file]").first
            await locator.set_input_files(str(path))
            await page.wait_for_timeout(500)
            tab.resume = path.name
            tab.resume_reason = route.reason
            tab.filled.append({"label": slot["label"], "value": path.name})
        except Exception as exc:
            tab.needs_you.append({"label": slot["label"], "why": f"could not attach: {exc}"})

    # ── answering, re-running, finishing ──────────────────────────────────

    async def answer(
        self,
        label: str,
        value: str,
        *,
        kind: str = "text",
        remember: bool = True,
        note: str = "",
    ) -> dict[str, Any]:
        """Answer a blocked question, and let every tab waiting on it carry on.

        Storing is the point. A question answered once should never be asked
        again, which is the whole reason a tab stops rather than skipping.

        An empty *value* means "this one is deliberately left blank": the
        question stops blocking, and the tab shows it as something the
        applicant decides. Plenty of form questions should not be answered
        from a store at all, either because they depend on the posting, like
        which office you want, or because inventing one would put something
        untrue on an application. Recording that decision is worth as much as
        recording an answer, because otherwise the same question stops the
        next run too.
        """
        async with self._lock:
            if remember:
                self._remember(label, value, kind, note)
            key = label.strip().casefold()
            waiting = [
                tab.id
                for tab in self.tabs.values()
                if tab.state is TabState.BLOCKED
                and any(q.label.strip().casefold() == key for q in tab.questions)
            ]
            for tab_id in waiting:
                if tab_id in self._pages:
                    await self._fill(self.tabs[tab_id])
        return {"stored": remember, "unblocked": waiting, **self.status()}

    def _remember(self, label: str, value: str, kind: str, note: str = "") -> None:
        """Write an answer, or a decision to leave it blank, into the bank."""
        from job_sentinel.profile import AnswerField, FieldKind, load_answers, save_answers
        from job_sentinel.profile.answers import normalise

        bank = load_answers(self._answers_path)
        wording = normalise(label)
        slug = wording.replace(" ", "_")[:48] or f"q_{uuid.uuid4().hex[:6]}"
        blank = not value.strip()
        try:
            control = FieldKind(kind)
        except ValueError:
            control = FieldKind.TEXT

        existing = next((f for f in bank.fields if f.id == slug), None)
        if existing is not None:
            existing.value = None if blank else value
            if note:
                existing.note = note
            if wording and wording not in existing.match:
                existing.match.append(wording)
        else:
            bank.fields.append(
                AnswerField(
                    id=slug,
                    match=[wording],
                    kind=control,
                    value=None if blank else value,
                    note=note or ("left blank on purpose" if blank else ""),
                )
            )
        # A field with no value has to be listed as the applicant's, or the
        # filler treats it as a stored answer it simply failed to apply.
        if blank and slug not in bank.private:
            bank.private.append(slug)
        elif not blank and slug in bank.private:
            bank.private.remove(slug)
        save_answers(bank, self._answers_path)

    async def rescan(self, tab_id: str) -> dict[str, Any]:
        """Fill a tab again, picking up anything answered since."""
        async with self._lock:
            tab = self.tabs.get(tab_id)
            if tab is None or tab_id not in self._pages:
                msg = f"no open tab {tab_id}"
                raise LookupError(msg)
            await self._fill(tab)
            return tab.summary()

    async def skip(self, tab_id: str) -> dict[str, Any]:
        """Give up on one posting and open the next in its place."""
        async with self._lock:
            tab = self.tabs.get(tab_id)
            if tab is None:
                msg = f"no tab {tab_id}"
                raise LookupError(msg)
            tab.state = TabState.FAILED
            tab.note = "skipped"
            page = self._pages.pop(tab_id, None)
            if page is not None:
                await page.close()
            await self._pump()
        return self.status()

    async def submit(self, tab_id: str) -> dict[str, Any]:
        """Press the form's own submit button.

        Reached only from the ``__jsSubmit`` binding, which is reached only
        from the button in that tab's overlay. There is no API route to this
        and nothing calls it on a timer or in a loop: one click by one person
        sends one application.
        """
        tab = self.tabs.get(tab_id)
        page = self._pages.get(tab_id)
        if tab is None or page is None:
            return {"ok": False, "reason": "that tab is gone"}
        if tab.state is TabState.SUBMITTED:
            return {"ok": False, "reason": "this one has already been submitted"}

        found = await page.evaluate(
            "() => { const c = window.__jsFill.findSubmitControl();"
            " if (!c) return null;"
            " c.scrollIntoView({ block: 'center' });"
            " return (c.innerText || c.value || 'submit').trim(); }"
        )
        if not found:
            tab.note = "could not find the form's own submit button"
            return {"ok": False, "reason": tab.note}

        await page.wait_for_timeout(300)
        box = await page.evaluate(
            "() => { const c = window.__jsFill.findSubmitControl();"
            " if (!c) return null; const b = c.getBoundingClientRect();"
            " return { x: Math.round(b.left + b.width / 2),"
            "          y: Math.round(b.top + b.height / 2) }; }"
        )
        if not box:
            return {"ok": False, "reason": "the submit button moved away"}

        await self._click_at(page, box["x"], box["y"])
        await page.wait_for_timeout(2500)

        tab.state = TabState.SUBMITTED
        tab.note = f"you submitted this one ({found})"
        self._mark_submitted(tab)
        logger.info("Apply runner: submitted by hand | {}", tab.url)
        # The slot is free now. Refilled in the background so the overlay gets
        # its answer without waiting for the next form to load and fill.
        refill = asyncio.create_task(self._refill())
        self._refills.add(refill)
        refill.add_done_callback(self._refills.discard)
        return {"ok": True, "button": found, "url": tab.url}

    async def next_step(self, tab_id: str) -> dict[str, Any]:
        """Move a multi-page form on, then fill the page that follows.

        Workday is five or six pages and the last one carries the submit.
        Advancing is not submitting, so this is allowed to click Next; it
        refuses to touch anything whose text reads like a submission, which
        is checked here rather than trusted to the page.
        """
        async with self._lock:
            tab = self.tabs.get(tab_id)
            page = self._pages.get(tab_id)
            if tab is None or page is None:
                msg = f"no open tab {tab_id}"
                raise LookupError(msg)

            spot = await page.evaluate(_NEXT_BUTTON_JS, True)
            if not spot:
                return {"ok": False, "reason": "no next-page button on this step"}
            await self._click_at(page, spot["x"], spot["y"])
            await page.wait_for_timeout(2500)
            await self._fill(tab)
            return {"ok": True, "button": spot["text"], **tab.summary()}

    async def recheck(self, tab_id: str) -> dict[str, Any]:
        """See whether the fields left to a human have been answered yet.

        Deliberately not a re-fill. Nothing here types anything: it reads the
        controls the applicant was asked to complete and, once they all hold
        something, enables the Submit button. A re-fill would stamp over what
        they just typed.
        """
        tab = self.tabs.get(tab_id)
        page = self._pages.get(tab_id)
        if tab is None or page is None:
            msg = f"no open tab {tab_id}"
            raise LookupError(msg)
        if tab.state is TabState.SUBMITTED:
            return {"ready": False, "reason": "already submitted"}

        outstanding = [row["label"] for row in (*tab.needs_you, *tab.not_filled)]
        answered = await page.evaluate(_ANSWERED_JS, outstanding)
        done = {str(a) for a in answered}
        tab.needs_you = [r for r in tab.needs_you if r["label"] not in done]
        tab.not_filled = [r for r in tab.not_filled if r["label"] not in done]
        for label in done:
            tab.filled.append({"label": label, "value": "(you typed this)"})

        if not tab.needs_you and not tab.not_filled and not tab.questions:
            tab.state = TabState.FILLED
            tab.note = ""
        else:
            left = len(tab.needs_you) + len(tab.not_filled)
            tab.note = f"{left} still empty"
        self._write_receipt(tab)
        await self._paint(tab)
        return {"ready": tab.state is TabState.FILLED, "answered": sorted(done)}

    async def screenshot(self, tab_id: str) -> bytes:
        """A picture of one tab.

        The run is driven from somewhere else, so there has to be a way to
        see what the person at the machine is being shown without standing
        next to them.
        """
        page = self._pages.get(tab_id)
        if page is None:
            msg = f"no open tab {tab_id}"
            raise LookupError(msg)
        shot: bytes = await page.screenshot(full_page=False)
        return shot

    # ── what the run writes down ──────────────────────────────────────────

    def _record_gaps(self, tab: Tab) -> None:
        from job_sentinel.profile import load_gaps, record_gaps, save_gaps

        if not tab.questions:
            return
        try:
            log, added, bumped = record_gaps(
                [
                    {
                        "label": q.label,
                        "kind": q.kind,
                        "options": q.options,
                        "ats": tab.adapter,
                        "url": tab.url,
                    }
                    for q in tab.questions
                ],
                path=self._gaps_path,
                log=load_gaps(self._gaps_path),
            )
            if added or bumped:
                save_gaps(log, self._gaps_path)
        except OSError as exc:
            logger.debug("Apply runner: could not record gaps | {}", exc)

    def _write_receipt(self, tab: Tab) -> None:
        from job_sentinel.core.receipts import record_receipt, save_receipts

        try:
            log, _ = record_receipt(
                {
                    "url": tab.url,
                    "title": tab.title,
                    "company": tab.company,
                    "ats": tab.adapter,
                    "resume": tab.resume,
                    "resume_reason": tab.resume_reason,
                    "fields": [
                        *(
                            {"label": f["label"], "outcome": "filled", "value": f.get("value", "")}
                            for f in tab.filled
                        ),
                        *(
                            {"label": f["label"], "outcome": "needs_you", "reason": f["why"]}
                            for f in tab.needs_you
                        ),
                        *(
                            {"label": f["label"], "outcome": "not_filled", "reason": f["why"]}
                            for f in tab.not_filled
                        ),
                    ],
                },
                path=self._receipts_path,
            )
            save_receipts(log, self._receipts_path)
        except (OSError, ValueError) as exc:
            logger.debug("Apply runner: could not write the receipt | {}", exc)

    def _mark_submitted(self, tab: Tab) -> None:
        from job_sentinel.core.receipts import mark_submitted, save_receipts

        try:
            log, moved = mark_submitted(tab.url, path=self._receipts_path)
            if moved:
                save_receipts(log, self._receipts_path)
        except OSError as exc:
            logger.debug("Apply runner: could not mark the receipt | {}", exc)

    # ── the overlay ───────────────────────────────────────────────────────

    async def _paint(self, tab: Tab) -> None:
        """Show the tab what happened, and a Submit button if it earned one."""
        page = self._pages.get(tab.id)
        if page is None:
            return
        payload = {
            "adapter": tab.adapter or "this form",
            "filled": tab.filled,
            "needsYou": [
                *tab.needs_you,
                *({"label": q.label, "why": "waiting on an answer"} for q in tab.questions),
            ],
            "notFilled": tab.not_filled,
            "resume": tab.resume,
            "state": tab.state.value,
            "note": tab.note,
            "ready": tab.state is TabState.FILLED,
            # Shown instead of the submit button when the form is not on
            # screen yet, which on Workday means an account is in the way.
            "gated": any(r["label"] == "The application form" for r in tab.needs_you),
            "hasNext": bool(await page.evaluate(_NEXT_BUTTON_JS, False)),
        }
        try:
            await page.evaluate(_PAINT_JS, payload)
        except Exception as exc:
            logger.debug("Apply runner: could not paint the overlay | {}", exc)


#: What this page is asking for before it will show a form, or "".
#:
#: A password box is the giveaway, and the wording tells the applicant which
#: of the two things they have to do. Returning the action rather than a bare
#: boolean is what lets the overlay say "sign in" or "create an account"
#: instead of "no form found".
_SIGN_IN_JS = """
() => {
  const ns = window.__jsFill;
  const visible = (el) => el && ns.isVisible(el);
  const pw = [...document.querySelectorAll("input[type=password]")].filter(visible);
  const body = ((document.body && document.body.innerText) || "").toLowerCase();

  // Workday asks you to pick a sign-in method before it shows a password
  // box at all, so looking for one finds nothing on the step that is most
  // certainly a sign-in. The buttons are the giveaway there.
  const buttons = [...document.querySelectorAll("button, a, [role=button]")]
    .filter(visible)
    .map((el) => (ns.visibleText(el) || "").trim().toLowerCase());
  const methodOffered = buttons.some((t) =>
    /^(sign in with|continue with|create account|sign in$|log in$)/.test(t),
  );

  if (!pw.length && !methodOffered) return "";

  const wantsNew = /create account|sign up|register|new account/.test(body);
  if (wantsNew && (pw.length > 1 || !pw.length)) return "sign in or create an account";
  return "sign in";
}
"""

#: Where the button is that moves a multi-page form on, if there is one.
#:
#: Anything that reads like a submission is excluded here rather than left to
#: the caller. Advancing a page and sending an application are one click
#: apart on a Workday form, and only one of them is reversible.
#: Pass ``true`` to scroll the button into view before measuring it, which
#: is what clicking needs and what merely asking "is there one?" must not do.
#: Take the panel out of the way of a click, and put it back.
_HIDE_OVERLAY_JS = """
(hide) => {
  const host = document.getElementById("job-sentinel-filler");
  if (host) host.style.visibility = hide ? "hidden" : "";
}
"""

_NEXT_BUTTON_JS = """
(scroll) => {
  const ns = window.__jsFill;
  const WANT = /^(next|continue|save and continue|save & continue|next step|proceed)$/i;
  const SKIP = /submit|apply now|send application|finish|complete application/i;
  for (const el of document.querySelectorAll("button, a, [role=button], input[type=button]")) {
    if (!ns.isVisible(el) || el.disabled) continue;
    const text = (ns.visibleText(el) || el.value || "").trim();
    if (!WANT.test(text) || SKIP.test(text)) continue;
    // Only when the caller is about to click. Every repaint of the panel
    // asks this question too, and scrolling as a side effect of asking it
    // jerked the page away from whatever was being read.
    if (scroll) el.scrollIntoView({ block: "center" });
    const b = el.getBoundingClientRect();
    if (!b.width || !b.height) continue;
    return { text, x: Math.round(b.left + b.width / 2), y: Math.round(b.top + b.height / 2) };
  }
  return null;
}
"""

#: The resume already sitting in an upload field, if any.
_ATTACHED_RESUME_JS = """
() => {
  const ns = window.__jsFill;
  for (const u of ns.findUploads()) {
    const file = u.input.files && u.input.files[0];
    if (file) return { label: u.label, name: file.name };
  }
  return null;
}
"""

#: Empty one control, by index into the last scan.
#:
#: Through the page's own value setter rather than the keyboard, so a widget
#: that has moved focus elsewhere cannot turn a clear into a select-all over
#: the whole document.
_CLEAR_JS = "(i) => window.__jsFill.clearAt(i)"

#: What a control holds now, by index into the last scan.
#:
#: Used after typing for real into a field that reverted a scripted value.
#: Reading it back is the only way to tell the two apart.
_TYPED_VALUE_JS = "(i) => window.__jsFill.valueAt(i)"

#: Where the button is that clears a cookie banner, declining if it can.
#:
#: The tiers are in order of preference: refuse everything, then essential
#: only, then a bare close. Accepting is deliberately absent. A banner that
#: offers nothing but Accept is left alone and the applicant decides.
_DECLINE_COOKIES_JS = """
() => {
  const ns = window.__jsFill;
  const TIERS = [
    /^(reject all|decline all|reject|decline|refuse all|deny all)$/i,
    /^(only (necessary|essential)|necessary only|essential only|use necessary cookies only)$/i,
    /^(manage|close|dismiss|got it|ok)$/i,
  ];
  const nodes = [...document.querySelectorAll("button, a, [role=button]")];
  for (const WANT of TIERS) {
    for (const el of nodes) {
      if (!ns.isVisible(el) || el.disabled) continue;
      const text = (ns.visibleText(el) || el.value || "").trim();
      if (!WANT.test(text)) continue;
      const b = el.getBoundingClientRect();
      if (!b.width || !b.height) continue;
      return { text, x: Math.round(b.left + b.width / 2), y: Math.round(b.top + b.height / 2) };
    }
  }
  return null;
}
"""

#: Where the Apply button is, if the page is still showing the advert.
#:
#: Matched on the words a person reads, like everything else here. "Apply
#: with LinkedIn" and "Apply with Indeed" are excluded on purpose: they hand
#: the application to a third party and sign in as somebody.
#: A bot check standing between the runner and the form.
#:
#: Solving one is the applicant's, always. Saying so is the point of this:
#: GreenLancer's Rippling board put a Cloudflare challenge in front of the
#: advert and the tab reported "no form on this page yet", which sends him
#: looking for an application step that is not the problem.
_CAPTCHA_JS = """
() => {
  const ns = window.__jsFill;
  const CHALLENGE = /recaptcha|hcaptcha|turnstile|challenges\\.cloudflare/i;
  const frames = [...document.querySelectorAll("iframe")].filter(
    (f) => ns.isVisible(f) && CHALLENGE.test(f.src || ""),
  );
  if (frames.length) return "clear a bot check";
  const body = (document.body && document.body.innerText) || "";
  if (/verify you are human|performing security verification|i'?m not a robot/i.test(body)) {
    return "clear a bot check";
  }
  return "";
}
"""

_APPLY_BUTTON_JS = """
() => {
  const ns = window.__jsFill;
  // Apply Manually first. Workday's other offer, Autofill with Resume,
  // parses the PDF and guesses at fields the answer bank already knows
  // exactly, and then those guesses have to be found and corrected.
  const TIERS = [
    /^(apply manually|enter manually|fill out application|complete application manually)$/i,
    /^(apply|apply now|apply for this job|start( your)? application|i'?m interested)$/i,
  ];
  // Signing in as somebody through a third party is the applicant's to do.
  const SKIP = /linkedin|indeed|google|facebook|seek|xing|autofill|last application/i;
  // menuitem is here because PACCAR's Apply now is a dropdown: the first
  // click opens a menu whose only entry is another Apply Now, and without
  // this the loop clicked the toggle three times and gave up on the advert.
  const nodes = [...document.querySelectorAll(
    "a, button, [role=button], [role=menuitem], input[type=submit]",
  )];
  for (const WANT of TIERS) {
    for (const el of nodes) {
      // Clicked already on an earlier pass of this same page. Without the
      // mark the loop keeps choosing whichever matching control sits
      // highest in the document, which is the one that did nothing.
      if (el.dataset && el.dataset.jsApplyTried) continue;
      if (!ns.isVisible(el) || el.disabled) continue;
      const text = (ns.visibleText(el) || el.value || "").trim();
      if (!WANT.test(text) || SKIP.test(text)) continue;
      el.scrollIntoView({ block: "center" });
      const b = el.getBoundingClientRect();
      if (!b.width || !b.height) continue;
      if (el.dataset) el.dataset.jsApplyTried = "1";
      return { text, x: Math.round(b.left + b.width / 2), y: Math.round(b.top + b.height / 2) };
    }
  }
  return null;
}
"""

#: Which of the named labels now hold a value.
#:
#: Reads only. The scan is redone because a form can add or move controls
#: while someone fills it in, and a stale element reference would report on a
#: field that is no longer on the page.
_ANSWERED_JS = """
(labels) => {
  const ns = window.__jsFill;
  const wanted = new Set(labels);
  const scan = ns.labels();
  const done = [];
  for (const f of scan.fields || []) {
    if (wanted.has(f.label) && ns.valueAt(f.i)) done.push(f.label);
  }
  return done;
}
"""

#: Draws the overlay and wires its Submit button to the binding.
#:
#: The button is the only way to submit. It is deliberately disabled while
#: anything still needs a human, and its label says what it is about to do,
#: because the one thing nobody should be surprised by is an application
#: having gone out.
_PAINT_JS = """
(data) => {
  const ns = window.__jsFill;
  if (!window.__jsOverlay) {
    window.__jsOverlay = ns.createOverlay({ adapterLabel: data.adapter, onScan: null });
  }
  const o = window.__jsOverlay;
  o.setGroups({ filled: data.filled, needsYou: data.needsYou, notFilled: data.notFilled });
  o.setCount(`${data.filled.length} filled`);

  if (data.state === "blocked") {
    o.setStatus(data.note || "Waiting on an answer.", true);
    o.setAction("Waiting for an answer", null, { disabled: true });
    return;
  }
  if (data.state === "submitted") {
    o.setStatus(data.note || "Submitted.", "good");
    o.setAction("Submitted", null, { disabled: true });
    return;
  }
  // Nothing to fill because the form is not on screen. On Workday that
  // means an account, which is the applicant's to create.
  if (data.gated) {
    o.setStatus(data.note || "No form on this page yet.", true);
    const again = async () => {
      o.setStatus("Looking for the form…");
      o.setAction("Looking…", null, { disabled: true });
      const out = await window.__jsRescan();
      if (out && out.counts && out.counts.filled) return;
      o.setStatus("Still no form here. Finish signing in, then press this again.", true);
      o.setAction("I have signed in, fill the form", again, { ready: true });
    };
    o.setAction("I have signed in, fill the form", again, { ready: true });
    return;
  }

  if (!data.ready) {
    o.setStatus(
      (data.note ? data.note + ". " : "") +
        "Click a row to jump to the field. Type it, then press the button.",
      true,
    );
    const recheck = async () => {
      o.setStatus("Checking…");
      const out = await window.__jsRecheck();
      if (!out || !out.ready) {
        o.setStatus("Still something empty. Click a row above to find it.", true);
        o.setAction("I have filled these, check again", recheck, {});
      }
    };
    o.setAction("I have filled these, check again", recheck, {});
    return;
  }

  // A page of a multi-page form. Moving on is not submitting, and the
  // button says which it is so neither can be mistaken for the other.
  if (data.hasNext) {
    o.setStatus(
      `Everything on this page is filled${data.resume ? ", resume attached" : ""}. ` +
        "Read it, then go to the next step.",
      "good",
    );
    const advance = async () => {
      o.setStatus("Going to the next step…");
      o.setAction("Working…", null, { disabled: true });
      const out = await window.__jsNext();
      if (!out || !out.ok) {
        o.setStatus(`Could not move on: ${(out && out.reason) || "unknown"}`, true);
        o.setAction("Next step", advance, { ready: true });
      }
    };
    o.setAction("Next step", advance, { ready: true });
    return;
  }

  const send = async () => {
    o.setStatus("Submitting\\u2026");
    o.setAction("Submitting\\u2026", null, { disabled: true });
    const out = await window.__jsSubmit();
    if (out && out.ok) {
      o.setStatus("Submitted.", "good");
      o.setAction("Submitted", null, { disabled: true });
    } else {
      o.setStatus(`Not submitted: ${(out && out.reason) || "unknown"}`, true);
      o.setAction("Submit this application", send, { ready: true });
    }
  };

  o.setStatus(
    `Everything filled${data.resume ? ", resume attached: " + data.resume : ""}. ` +
      "Read it, then submit.",
    "good",
  );
  o.setAction("Submit this application", send, { ready: true });
}
"""


_RUNNER: ApplyRunner | None = None


def get_runner(**kwargs: Any) -> ApplyRunner:
    """The one runner for this process.

    A second headed browser filling the same queue would double-apply, so
    there is deliberately only ever one.
    """
    global _RUNNER
    if _RUNNER is None:
        _RUNNER = ApplyRunner(**kwargs)
    return _RUNNER
