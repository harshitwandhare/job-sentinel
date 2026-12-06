/**
 * Tests for the apply queue's state machine.
 *
 * Run with `node --test tests/extension/`. No test framework and no browser:
 * `extension/queue-core.js` deliberately holds the parts of the queue that are
 * just data, so the rules can be checked without faking a whole extension
 * runtime. The worker around it is `chrome.*` calls and event wiring, which is
 * verified by using it, not by mocking it.
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const Q = require(path.join(__dirname, "..", "..", "extension", "queue-core.js"));
const S = Q.State;

/** A queue in the shape the worker stores. */
function queue(states, { running = true, concurrency = 5 } = {}) {
  return {
    running,
    concurrency,
    rows: states.map((state, i) => ({
      id: `r${i}`,
      url: `https://boards.greenhouse.io/acme/jobs/${i}`,
      state,
      tabId: null,
      filled: 0,
      needsYou: 0,
      notFilled: 0,
      note: "",
    })),
  };
}

// ── rows ────────────────────────────────────────────────────────────────────

test("toRows accepts bare URL strings and names the row after the host", () => {
  const rows = Q.toRows(["https://jobs.lever.co/acme/abc"]);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].company, "jobs.lever.co");
  assert.equal(rows[0].state, S.QUEUED);
  assert.equal(rows[0].tabId, null);
});

test("toRows prefers the posting's own company over the host", () => {
  const rows = Q.toRows([{ url: "https://jobs.lever.co/acme/abc", employer: "Acme" }]);
  assert.equal(rows[0].company, "Acme");
});

test("toRows drops a duplicate URL within one batch", () => {
  const rows = Q.toRows([
    "https://jobs.lever.co/acme/abc",
    "https://jobs.lever.co/acme/abc",
    "https://jobs.lever.co/acme/def",
  ]);
  assert.equal(rows.length, 2);
});

test("toRows drops a URL already in the queue", () => {
  // The same req reaches the tracker from several sources. Opening it twice
  // would be two applications to one posting, which boards notice.
  const existing = Q.toRows(["https://jobs.lever.co/acme/abc"]);
  const fresh = Q.toRows(
    ["https://jobs.lever.co/acme/abc", "https://jobs.lever.co/acme/def"],
    { existing },
  );
  assert.equal(fresh.length, 1);
  assert.equal(fresh[0].url, "https://jobs.lever.co/acme/def");
});

test("toRows ignores entries with no usable URL", () => {
  assert.equal(Q.toRows(["", "   ", {}, { url: "" }, null]).length, 0);
});

test("toRows gives every row a distinct id", () => {
  const rows = Q.toRows(["https://a.com/1", "https://b.com/2", "https://c.com/3"]);
  assert.equal(new Set(rows.map((r) => r.id)).size, 3);
});

test("hostOf survives a string that is not a URL", () => {
  assert.equal(Q.hostOf("not a url"), "");
  assert.equal(Q.hostOf("https://www.example.com/x"), "example.com");
});

// ── concurrency ─────────────────────────────────────────────────────────────

test("clampConcurrency holds the limit between 1 and the ceiling", () => {
  assert.equal(Q.clampConcurrency(0), 1);
  assert.equal(Q.clampConcurrency(-3), 1);
  assert.equal(Q.clampConcurrency(500), Q.MAX_CONCURRENCY);
  assert.equal(Q.clampConcurrency(3), 3);
  assert.equal(Q.clampConcurrency("4"), 4);
  assert.equal(Q.clampConcurrency(2.9), 2);
  assert.equal(Q.clampConcurrency("nonsense"), Q.DEFAULT_CONCURRENCY);
  assert.equal(Q.clampConcurrency(undefined), Q.DEFAULT_CONCURRENCY);
});

test("slotsFree counts only the states that hold a tab open", () => {
  const q = queue(
    [S.OPENING, S.SCANNING, S.FILLED, S.NEEDS_ATTENTION, S.SUBMITTED, S.QUEUED],
    { concurrency: 5 },
  );
  // Only opening and scanning are in flight. A filled tab is the applicant's
  // to read, and it must not hold the queue back.
  assert.equal(Q.slotsFree(q), 3);
});

test("slotsFree never goes negative when the limit is lowered mid-run", () => {
  const q = queue([S.OPENING, S.OPENING, S.SCANNING], { concurrency: 1 });
  assert.equal(Q.slotsFree(q), 0);
});

// ── the pump ────────────────────────────────────────────────────────────────

test("nextToOpen opens nothing while the queue is paused", () => {
  const q = queue([S.QUEUED, S.QUEUED], { running: false });
  assert.deepEqual(Q.nextToOpen(q), []);
});

test("nextToOpen fills the free slots and no more", () => {
  const q = queue([S.OPENING, S.QUEUED, S.QUEUED, S.QUEUED], { concurrency: 3 });
  assert.equal(Q.nextToOpen(q).length, 2);
});

test("nextToOpen returns nothing when every slot is busy", () => {
  const q = queue([S.OPENING, S.SCANNING, S.QUEUED], { concurrency: 2 });
  assert.deepEqual(Q.nextToOpen(q), []);
});

test("nextToOpen only ever picks queued rows", () => {
  const q = queue([S.FAILED, S.SKIPPED, S.SUBMITTED, S.NEEDS_ATTENTION, S.QUEUED]);
  const picked = Q.nextToOpen(q);
  assert.equal(picked.length, 1);
  assert.equal(picked[0].state, S.QUEUED);
});

test("isDrained is false while anything is queued or in flight", () => {
  assert.equal(Q.isDrained(queue([S.QUEUED])), false);
  assert.equal(Q.isDrained(queue([S.OPENING])), false);
  assert.equal(Q.isDrained(queue([S.SCANNING])), false);
});

test("isDrained is true once only finished and waiting-on-you rows remain", () => {
  // A row that needs the applicant is not work the queue can advance, so the
  // run is over even though the applicant's is not.
  assert.equal(Q.isDrained(queue([S.FILLED, S.NEEDS_ATTENTION, S.SUBMITTED])), true);
  assert.equal(Q.isDrained(queue([])), true);
});

// ── reports ─────────────────────────────────────────────────────────────────

test("a pass that left anything for a human is needs_attention", () => {
  assert.equal(Q.stateFromReport({ filled: 40, needsYou: 1 }), S.NEEDS_ATTENTION);
  assert.equal(Q.stateFromReport({ filled: 0, needsYou: 9 }), S.NEEDS_ATTENTION);
});

test("a pass that left nothing for a human is filled", () => {
  assert.equal(Q.stateFromReport({ filled: 22, needsYou: 0 }), S.FILLED);
  assert.equal(Q.stateFromReport({}), S.FILLED);
});

// ── closing a tab ───────────────────────────────────────────────────────────

test("a tab closed before it reported frees its slot as skipped", () => {
  // Otherwise the row sits active forever and wedges the queue behind a tab
  // that will never report.
  assert.equal(Q.stateOnTabClosed({ state: S.OPENING }), S.SKIPPED);
  assert.equal(Q.stateOnTabClosed({ state: S.SCANNING }), S.SKIPPED);
});

test("closing a filled tab keeps the state it reached", () => {
  // Closing a finished tab is the normal way to finish one.
  assert.equal(Q.stateOnTabClosed({ state: S.FILLED }), S.FILLED);
  assert.equal(Q.stateOnTabClosed({ state: S.NEEDS_ATTENTION }), S.NEEDS_ATTENTION);
});

test("closing a tab never undoes a terminal state", () => {
  for (const state of [S.SUBMITTED, S.FAILED, S.SKIPPED]) {
    assert.equal(Q.stateOnTabClosed({ state }), state);
  }
});

// ── display ─────────────────────────────────────────────────────────────────

test("sortRows puts what needs a human first and finished work last", () => {
  const rows = queue([S.SUBMITTED, S.QUEUED, S.NEEDS_ATTENTION, S.FILLED, S.OPENING]).rows;
  assert.deepEqual(Q.sortRows(rows).map((r) => r.state), [
    S.NEEDS_ATTENTION,
    S.FILLED,
    S.OPENING,
    S.QUEUED,
    S.SUBMITTED,
  ]);
});

test("sortRows does not mutate the array it was given", () => {
  const rows = queue([S.SUBMITTED, S.NEEDS_ATTENTION]).rows;
  const before = rows.map((r) => r.state);
  Q.sortRows(rows);
  assert.deepEqual(rows.map((r) => r.state), before);
});

test("every state has a label the panel can show", () => {
  for (const state of Object.values(S)) {
    assert.equal(typeof Q.LABEL[state], "string", `no label for ${state}`);
    assert.ok(Q.LABEL[state].length > 0);
  }
});

test("tally counts rows by state", () => {
  const rows = queue([S.QUEUED, S.QUEUED, S.FILLED]).rows;
  assert.deepEqual(Q.tally(rows), { [S.QUEUED]: 2, [S.FILLED]: 1 });
});

// ── the rule the whole design rests on ──────────────────────────────────────

test("submitted is never reachable from a tab report or a tab close", () => {
  // Only the applicant marks a row submitted. If either machine-driven path
  // could produce it, the panel would claim an application that was never
  // sent.
  for (const needsYou of [0, 1, 50]) {
    assert.notEqual(Q.stateFromReport({ needsYou }), S.SUBMITTED);
  }
  for (const state of Object.values(S)) {
    if (state === S.SUBMITTED) continue;
    assert.notEqual(Q.stateOnTabClosed({ state }), S.SUBMITTED);
  }
});
