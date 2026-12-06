/**
 * queue-core.js — the apply queue's pure logic, with nothing browser-shaped in
 * it.
 *
 * The worker that owns the queue cannot be unit tested: it is a service worker
 * full of `chrome.*` calls, event listeners registered at load, and a lifetime
 * the browser ends whenever it likes. Everything in here is the part of the
 * queue that is just data, so the state machine can be checked without faking
 * an entire extension runtime.
 *
 * Loaded two ways on purpose:
 *   - `importScripts("queue-core.js")` in the service worker, and a `<script>`
 *     tag in the panel, both of which get `globalThis.JSQueue`.
 *   - `require()` under `node --test`.
 */

"use strict";

(() => {
  /**
   * Row states, in the order a row moves through them.
   *
   * `needs_attention` is deliberately not a failure. It is the normal end
   * state for a form that asks something the answer bank has never seen,
   * which is most forms. `submitted` is only ever set by the applicant.
   */
  const State = {
    QUEUED: "queued",
    OPENING: "opening",
    SCANNING: "scanning",
    FILLED: "filled",
    NEEDS_ATTENTION: "needs_attention",
    SUBMITTED: "submitted",
    FAILED: "failed",
    SKIPPED: "skipped",
  };

  /** States that occupy a slot against the concurrency limit. */
  const ACTIVE = new Set([State.OPENING, State.SCANNING]);

  /** States a row cannot leave on its own. */
  const TERMINAL = new Set([State.SUBMITTED, State.FAILED, State.SKIPPED]);

  /** How many tabs may be open and filling at once, unless told otherwise. */
  const DEFAULT_CONCURRENCY = 5;

  /** Hard ceiling. Past this the browser is the bottleneck, not the queue. */
  const MAX_CONCURRENCY = 10;

  /** What each state is called in the panel, in plain words. */
  const LABEL = {
    [State.QUEUED]: "queued",
    [State.OPENING]: "opening",
    [State.SCANNING]: "filling",
    [State.FILLED]: "filled",
    [State.NEEDS_ATTENTION]: "needs you",
    [State.SUBMITTED]: "submitted",
    [State.FAILED]: "failed",
    [State.SKIPPED]: "skipped",
  };

  /** Rows in these states still have a live tab worth focusing. */
  const HAS_TAB = new Set([
    State.OPENING,
    State.SCANNING,
    State.FILLED,
    State.NEEDS_ATTENTION,
  ]);

  /** Display order: whatever wants a human first, finished work last. */
  const RANK = {
    [State.NEEDS_ATTENTION]: 0,
    [State.FILLED]: 1,
    [State.SCANNING]: 2,
    [State.OPENING]: 3,
    [State.QUEUED]: 4,
    [State.FAILED]: 5,
    [State.SKIPPED]: 6,
    [State.SUBMITTED]: 7,
  };

  function hostOf(url) {
    try {
      return new URL(url).hostname.replace(/^www\./, "");
    } catch {
      return "";
    }
  }

  /**
   * Build rows from postings or bare URL strings.
   *
   * Deduplicated on the URL, because the same req reaches the tracker from
   * several sources and opening it twice would be two applications to one
   * posting, which some boards refuse and all of them notice.
   */
  function toRows(postings, { now = Date.now, existing = [] } = {}) {
    const seen = new Set(existing.map((r) => r.url));
    const rows = [];
    const stamp = now();
    for (const p of postings || []) {
      const url = (typeof p === "string" ? p : p?.url || "").trim();
      if (!url || seen.has(url)) continue;
      seen.add(url);
      rows.push({
        id: `r${rows.length}_${stamp.toString(36)}_${Math.random().toString(36).slice(2, 7)}`,
        url,
        company: (typeof p === "string" ? "" : p.employer || p.company || "") || hostOf(url),
        title: typeof p === "string" ? "" : p.title || "",
        location: typeof p === "string" ? "" : p.location || "",
        appId: typeof p === "string" ? null : p.id || null,
        state: State.QUEUED,
        tabId: null,
        adapter: null,
        filled: 0,
        needsYou: 0,
        notFilled: 0,
        note: "",
        resume: null,
        updated: stamp,
      });
    }
    return rows;
  }

  function clampConcurrency(n) {
    const v = Number(n);
    if (!Number.isFinite(v)) return DEFAULT_CONCURRENCY;
    return Math.max(1, Math.min(MAX_CONCURRENCY, Math.floor(v)));
  }

  /** How many more tabs may be opened right now. */
  function slotsFree(queue) {
    const limit = clampConcurrency(queue.concurrency ?? DEFAULT_CONCURRENCY);
    const active = (queue.rows || []).filter((r) => ACTIVE.has(r.state)).length;
    return Math.max(0, limit - active);
  }

  /** The rows a pump pass should open, respecting the limit. */
  function nextToOpen(queue) {
    if (!queue.running) return [];
    const slots = slotsFree(queue);
    if (slots === 0) return [];
    return (queue.rows || []).filter((r) => r.state === State.QUEUED).slice(0, slots);
  }

  /** True when nothing is in flight and nothing is waiting. */
  function isDrained(queue) {
    const rows = queue.rows || [];
    return !rows.some((r) => r.state === State.QUEUED || ACTIVE.has(r.state));
  }

  /**
   * What a tab's report means for its row.
   *
   * A pass that left anything for a human is `needs_attention` however many
   * fields it filled, because the count is not the question. The question is
   * whether the applicant still has to open the tab.
   */
  function stateFromReport({ needsYou = 0 } = {}) {
    return needsYou > 0 ? State.NEEDS_ATTENTION : State.FILLED;
  }

  /**
   * What closing a tab means for its row.
   *
   * A tab closed while opening or filling never reported, so the row would sit
   * active forever and hold a slot. Anything past that point keeps the state it
   * reached, because the applicant closing a filled tab is the normal way to
   * finish one.
   */
  function stateOnTabClosed(row) {
    if (TERMINAL.has(row.state)) return row.state;
    if (row.state === State.OPENING || row.state === State.SCANNING) return State.SKIPPED;
    return row.state;
  }

  function sortRows(rows) {
    return [...(rows || [])].sort((a, b) => (RANK[a.state] ?? 9) - (RANK[b.state] ?? 9));
  }

  function tally(rows) {
    const by = {};
    for (const r of rows || []) by[r.state] = (by[r.state] || 0) + 1;
    return by;
  }

  const api = {
    State,
    ACTIVE,
    TERMINAL,
    HAS_TAB,
    LABEL,
    RANK,
    DEFAULT_CONCURRENCY,
    MAX_CONCURRENCY,
    hostOf,
    toRows,
    clampConcurrency,
    slotsFree,
    nextToOpen,
    isDrained,
    stateFromReport,
    stateOnTabClosed,
    sortRows,
    tally,
  };

  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (typeof globalThis !== "undefined") globalThis.JSQueue = api;
})();
