/**
 * background.js — the apply queue, and the only thing that knows about more
 * than one tab.
 *
 * A single filling pass lives in a content script and ends when its tab
 * closes. Nothing above it remembered what else was waiting, so a queue of a
 * few hundred screened postings cost one manual pass each. This worker is that
 * missing layer: it holds the queue, opens a bounded number of tabs, injects
 * the filler into each, and collects what every tab reports back.
 *
 * Three rules it keeps:
 *
 *   1. **It never submits.** The worker opens tabs and reads status. The submit
 *      click happens on the real form, by the applicant. There is no code path
 *      here that clicks, or synthesises a click on, a submit control.
 *   2. **Bounded concurrency.** Each row is a real page running its own
 *      scripts, and some ATS dropdowns only answer a real gesture. Opening the
 *      whole queue at once would not produce the whole queue of applications,
 *      it would produce an unusable browser.
 *   3. **State survives a restart.** A service worker is killed whenever the
 *      browser feels like it. Queue state lives in chrome.storage.session, not
 *      in a module variable, so waking up mid-run resumes instead of losing it.
 */

"use strict";

importScripts("queue-core.js");

const {
  State,
  ACTIVE,
  TERMINAL,
  DEFAULT_CONCURRENCY,
  clampConcurrency,
  toRows,
  nextToOpen,
  isDrained,
  stateFromReport,
  stateOnTabClosed,
} = globalThis.JSQueue;

const DEFAULT_API_BASE = "http://127.0.0.1:8000";

/** Where the queue lives between worker wake-ups. */
const KEY = "applyQueue";

// ─────────────────────────────────────────────────────────────── persistence

async function load() {
  const got = await chrome.storage.session.get([KEY]);
  return got[KEY] || { rows: [], concurrency: DEFAULT_CONCURRENCY, running: false };
}

async function save(queue) {
  await chrome.storage.session.set({ [KEY]: queue });
  // The panel is a separate page and may be closed. A failed send is normal.
  chrome.runtime.sendMessage({ type: "queue/changed", queue }).catch(() => {});
}

async function apiBase() {
  const got = await chrome.storage.local.get(["apiBase"]);
  return got.apiBase || DEFAULT_API_BASE;
}

// ── the queue ───────────────────────────────────────────────────────────────

/** Fetch the applications waiting to be filled from the local API. */
async function fetchQueue(limit) {
  const resp = await fetch(`${await apiBase()}/api/apply/queue?limit=${limit}`);
  if (!resp.ok) throw new Error(`the local API answered ${resp.status}`);
  const items = await resp.json();
  // An application already prefilled is not a lead, it is history.
  return items.filter((a) => !a.filled);
}

/**
 * Encode bytes as base64 without blowing the argument limit.
 *
 * `String.fromCharCode(...bytes)` on a 200 KB resume spreads two hundred
 * thousand arguments and throws. Chunked, it does not.
 */
function toBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

/**
 * The routed resume for a posting, as bytes the tab can attach.
 *
 * The worker does this hop rather than the content script. A content script's
 * fetch carries the employer's origin, so the local API would have to allow
 * every job board as an origin to answer it, and then any page the applicant
 * visits could read their answer bank. The worker has host permission and no
 * such problem.
 */
async function fetchResume(title, description = "") {
  const url =
    `${await apiBase()}/api/answers/resume/file` +
    `?title=${encodeURIComponent(title)}&description=${encodeURIComponent(description)}`;
  const resp = await fetch(url);
  if (!resp.ok) {
    let detail = `the local API answered ${resp.status}`;
    try {
      detail = (await resp.json()).detail || detail;
    } catch {
      /* not a JSON error body */
    }
    return { ok: false, reason: detail };
  }
  const name = (resp.headers.get("X-Resume-Variant") || "resume.pdf").split("/").pop();
  return {
    ok: true,
    name,
    bytes: toBase64(await resp.arrayBuffer()),
    variant: resp.headers.get("X-Resume-Variant") || "",
    reason: resp.headers.get("X-Resume-Reason") || "",
    confident: resp.headers.get("X-Resume-Confident") === "1",
  };
}

/**
 * Mark a posting's receipt as submitted.
 *
 * Only ever reached from `queue/mark`, which only the panel sends, which only
 * the applicant clicks. The filler has no path to this.
 */
async function markSubmitted(url) {
  try {
    await fetch(
      `${await apiBase()}/api/apply/receipt/submitted?url=${encodeURIComponent(url)}`,
      { method: "POST" },
    );
  } catch {
    // No server, or no receipt for this posting. The queue row still moved,
    // which is what the applicant is looking at.
  }
}

// ── the pump ────────────────────────────────────────────────────────────────

/**
 * Open tabs until the concurrency limit is reached.
 *
 * Tabs open in the background on purpose. The applicant is reading the panel,
 * and a tab stealing focus every few seconds while five forms fill themselves
 * is unusable. They focus a row when they are ready to look at it.
 */
async function pump() {
  const queue = await load();
  const waiting = nextToOpen(queue);

  if (!waiting.length) {
    // Nothing left to open. If nothing is in flight either, the run is over.
    if (queue.running && isDrained(queue)) {
      queue.running = false;
      await save(queue);
    }
    return;
  }

  for (const row of waiting) {
    row.state = State.OPENING;
    row.updated = Date.now();
  }
  await save(queue);

  for (const row of waiting) {
    try {
      const tab = await chrome.tabs.create({ url: row.url, active: false });
      await patch(row.id, { tabId: tab.id });
    } catch (err) {
      await patch(row.id, { state: State.FAILED, note: `could not open the tab: ${err.message}` });
    }
  }
}


/** Update one row and persist. Returns the row, or null if it is gone. */
async function patch(rowId, fields) {
  const queue = await load();
  const row = queue.rows.find((r) => r.id === rowId);
  if (!row) return null;
  Object.assign(row, fields, { updated: Date.now() });
  await save(queue);
  return row;
}

/**
 * Inject the filler into a tab that finished loading.
 *
 * Injection is per tab and on demand, so the extension holds no standing
 * content script on any ATS. A row that is not in the queue is a tab the
 * applicant opened themselves, and is left alone.
 */
async function injectInto(tabId) {
  const queue = await load();
  const row = queue.rows.find((r) => r.tabId === tabId);
  if (!row || TERMINAL.has(row.state)) return;

  await patch(row.id, { state: State.SCANNING });
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: [
        "fill/dom.js",
        "fill/registry.js",
        "fill/adapters/workday.js",
        "fill/adapters/greenhouse.js",
        "fill/adapters/lever.js",
        "fill/adapters/ashby.js",
        "fill/adapters/generic.js",
        "fill/overlay.js",
        "fill/queued.js",
      ],
    });
  } catch (err) {
    // A page the extension may not touch, a PDF, a chrome:// redirect, a
    // sign-in wall. Say which, rather than reporting a bare failure.
    await patch(row.id, {
      state: State.FAILED,
      note: `the filler could not run here: ${err.message}`,
    });
  }
}

// ───────────────────────────────────────────────────────────────── messages

chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  handle(msg, sender)
    .then((r) => respond({ ok: true, ...(r || {}) }))
    .catch((err) => respond({ ok: false, error: err.message }));
  return true; // keep the channel open for the async reply
});

async function handle(msg, sender) {
  switch (msg.type) {
    case "queue/state":
      return { queue: await load() };

    case "queue/load": {
      const postings = await fetchQueue(msg.limit || 100);
      const queue = await load();
      queue.rows = toRows(postings);
      queue.running = false;
      await save(queue);
      return { count: queue.rows.length };
    }

    case "queue/add": {
      const queue = await load();
      const fresh = toRows(msg.postings || [], { existing: queue.rows });
      queue.rows = queue.rows.concat(fresh);
      await save(queue);
      return { added: fresh.length };
    }

    case "queue/start": {
      const queue = await load();
      queue.running = true;
      if (msg.concurrency) queue.concurrency = clampConcurrency(msg.concurrency);
      await save(queue);
      await pump();
      return {};
    }

    case "queue/pause": {
      const queue = await load();
      queue.running = false;
      await save(queue);
      return {};
    }

    case "queue/clear": {
      await save({ rows: [], concurrency: DEFAULT_CONCURRENCY, running: false });
      return {};
    }

    case "queue/focus": {
      const queue = await load();
      const row = queue.rows.find((r) => r.id === msg.rowId);
      if (row?.tabId != null) {
        await chrome.tabs.update(row.tabId, { active: true });
        const tab = await chrome.tabs.get(row.tabId);
        await chrome.windows.update(tab.windowId, { focused: true });
      }
      return {};
    }

    case "queue/mark": {
      // The applicant saying what happened. `submitted` only ever arrives
      // from a human, never from the filler.
      const row = await patch(msg.rowId, { state: msg.state, note: msg.note || "" });
      if (row && msg.state === State.SUBMITTED) await markSubmitted(row.url);
      await pump();
      return {};
    }

    case "resume/for-tab": {
      // The tab does not know which posting it is. The worker does, and the
      // title is what the routing rules read, so the lookup belongs here.
      const queue = await load();
      const row = queue.rows.find((r) => r.tabId === sender.tab?.id);
      if (!row) return { ok: false, reason: "this tab is not in the queue" };
      return fetchResume(row.title || "", row.description || "");
    }

    // ── reported by the content script in a queued tab ──────────────────
    case "tab/report": {
      const queue = await load();
      const row = queue.rows.find((r) => r.tabId === sender.tab?.id);
      if (!row) return {};
      await patch(row.id, {
        state: stateFromReport(msg),
        adapter: msg.adapter ?? row.adapter,
        filled: msg.filled ?? 0,
        needsYou: msg.needsYou ?? 0,
        notFilled: msg.notFilled ?? 0,
        note: msg.note || "",
        resume: msg.resume ?? row.resume,
      });
      await pump();
      return {};
    }

    case "tab/failed": {
      const queue = await load();
      const row = queue.rows.find((r) => r.tabId === sender.tab?.id);
      if (row) await patch(row.id, { state: State.FAILED, note: msg.note || "" });
      await pump();
      return {};
    }

    default:
      throw new Error(`unknown message: ${msg.type}`);
  }
}

// ───────────────────────────────────────────────────────────────── tab hooks

chrome.tabs.onUpdated.addListener((tabId, info) => {
  if (info.status === "complete") injectInto(tabId);
});

/**
 * A closed tab marks its row and frees the slot.
 *
 * Closing a tab mid-fill used to be indistinguishable from a tab still
 * working, which wedged the queue behind a row that would never report.
 */
chrome.tabs.onRemoved.addListener(async (tabId) => {
  const queue = await load();
  const row = queue.rows.find((r) => r.tabId === tabId);
  if (!row) return;
  const next = stateOnTabClosed(row);
  await patch(row.id, {
    state: next,
    tabId: null,
    note: next === State.SKIPPED ? "tab closed before it reported" : row.note,
  });
  await pump();
});
