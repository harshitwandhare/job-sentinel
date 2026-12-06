/**
 * Tests for trying several stored wordings for one answer.
 *
 * The bank keeps alternatives because forms word the same option
 * differently. Looping per wording is correct and, for a custom dropdown that
 * must be opened and filtered each time, unusably slow: on a live Greenhouse
 * form eight dropdowns times five wordings did not finish inside 45 seconds.
 * So an adapter may take the whole list at once, and these tests hold both
 * paths to the same contract.
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = path.join(__dirname, "..", "..", "extension", "fill", "registry.js");

function loadRegistry() {
  const sandbox = { window: { location: { hostname: "example.test" } } };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(SOURCE, "utf8"), sandbox, { filename: SOURCE });
  return sandbox.window.__jsFill;
}

const ns = loadRegistry();
const FIELD = { label: "Degree", kind: "combobox" };

/** An adapter with only `fill`, recording what it was asked. */
function oneAtATime(accepts) {
  const tried = [];
  return {
    tried,
    async fill(_field, value) {
      tried.push(value);
      return accepts.includes(value) ? { ok: true } : { ok: false, reason: `no option reads "${value}"` };
    },
  };
}

/** An adapter that takes the whole list. */
function allAtOnce(accepts) {
  const calls = [];
  return {
    calls,
    async fill() {
      throw new Error("fillAll should have been used");
    },
    async fillAll(_field, candidates) {
      calls.push(candidates);
      const hit = candidates.find((c) => accepts.includes(c));
      return hit ? { ok: true, value: hit } : { ok: false, reason: "nothing fitted" };
    },
  };
}

// ── the fallback path ───────────────────────────────────────────────────────

test("wordings are tried in order and the first that fits wins", async () => {
  const adapter = oneAtATime(["Masters"]);
  const result = await ns.fillAny(adapter, FIELD, ["Master of Science", "Master's", "Masters"]);
  assert.equal(result.ok, true);
  assert.deepEqual(adapter.tried, ["Master of Science", "Master's", "Masters"]);
});

test("nothing after the one that fits is tried", async () => {
  const adapter = oneAtATime(["Master of Science"]);
  await ns.fillAny(adapter, FIELD, ["Master of Science", "Masters", "MS"]);
  assert.deepEqual(adapter.tried, ["Master of Science"]);
});

test("the value that actually landed comes back", async () => {
  // The caller records this, so it has to be the wording the form took, not
  // the one the bank prefers.
  const result = await ns.fillAny(oneAtATime(["MS"]), FIELD, ["Master of Science", "MS"]);
  assert.equal(result.value, "MS");
});

test("a failure keeps the last reason rather than inventing one", async () => {
  const result = await ns.fillAny(oneAtATime([]), FIELD, ["Masters", "MS"]);
  assert.equal(result.ok, false);
  assert.match(result.reason, /no option reads "MS"/);
});

test("an adapter that throws is a failed attempt, not a failed run", async () => {
  // One bad field must not abandon the rest of the form.
  const adapter = {
    async fill(_f, value) {
      if (value === "Masters") throw new Error("the menu went away");
      return { ok: true };
    },
  };
  const result = await ns.fillAny(adapter, FIELD, ["Masters", "MS"]);
  assert.equal(result.ok, true);
});

test("every wording throwing is reported, not swallowed", async () => {
  const adapter = {
    async fill() {
      throw new Error("the menu went away");
    },
  };
  const result = await ns.fillAny(adapter, FIELD, ["Masters"]);
  assert.equal(result.ok, false);
  assert.match(result.reason, /menu went away/);
});

test("an empty candidate list fails rather than claiming a fill", async () => {
  const result = await ns.fillAny(oneAtATime(["anything"]), FIELD, []);
  assert.equal(result.ok, false);
});

// ── the batched path ────────────────────────────────────────────────────────

test("an adapter offering fillAll gets the whole list once", async () => {
  const adapter = allAtOnce(["Master's Degree"]);
  const result = await ns.fillAny(adapter, FIELD, ["Master of Science", "Master's Degree", "MS"]);
  assert.equal(result.ok, true);
  assert.equal(result.value, "Master's Degree");
  assert.equal(adapter.calls.length, 1);
  assert.deepEqual(adapter.calls[0], ["Master of Science", "Master's Degree", "MS"]);
});

test("fillAll is used even when the first wording would have fitted", async () => {
  // Otherwise the slow path comes back for the commonest case.
  const adapter = allAtOnce(["Master of Science"]);
  await ns.fillAny(adapter, FIELD, ["Master of Science", "MS"]);
  assert.equal(adapter.calls.length, 1);
});

test("a batched failure is passed through as it is", async () => {
  const result = await ns.fillAny(allAtOnce([]), FIELD, ["Masters"]);
  assert.equal(result.ok, false);
  assert.equal(result.reason, "nothing fitted");
});
