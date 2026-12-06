/**
 * Tests for picking the resume slot and attaching a file to it.
 *
 * dom.js is written for a browser, so it is loaded here into a context with
 * the handful of globals the attach path touches. That is deliberately not a
 * DOM emulation: everything under test takes its elements as arguments, and
 * faking a whole document would only prove the fake works.
 *
 * The rule these tests exist to hold is that a fill is never reported unless
 * the control kept it. An application sent with no resume on it, logged as
 * filled, is the worst outcome this code can produce.
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = path.join(__dirname, "..", "..", "extension", "fill", "dom.js");

/** A minimal file input: enough shape for the attach path, nothing more. */
function fakeInput({ accept = "", files = [], keeps = true } = {}) {
  const input = {
    type: "file",
    accept,
    files,
    events: [],
    getAttribute: (name) => (name === "accept" ? accept : null),
    dispatchEvent(event) {
      this.events.push(event.type);
      return true;
    },
  };
  // A form that rejects the type clears the list again; model that by
  // refusing to keep what was assigned.
  Object.defineProperty(input, "files", {
    get() {
      return keeps ? this._files || files : [];
    },
    set(next) {
      this._files = next;
    },
  });
  return input;
}

function upload(label, opts = {}) {
  const input = fakeInput(opts);
  return { label, accept: opts.accept || "", input, target: input, multiple: false };
}

/** Load dom.js and hand back its namespace. */
function loadDom() {
  const sandbox = {
    window: {},
    // Node's Buffer silently drops invalid characters where the browser's
    // atob throws, and attachFile is expected to catch that throw.
    atob: (s) => {
      if (!/^[A-Za-z0-9+/]*={0,2}$/.test(s)) throw new Error("invalid base64");
      return Buffer.from(s, "base64").toString("binary");
    },
    Uint8Array,
    Event: class {
      constructor(type) {
        this.type = type;
      }
    },
    File: class {
      constructor(parts, name, opts) {
        this.name = name;
        this.type = opts?.type;
        this.size = parts[0].length;
      }
    },
    DataTransfer: class {
      constructor() {
        this.files = [];
        this.items = { add: (f) => this.files.push(f) };
      }
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(SOURCE, "utf8"), sandbox, { filename: SOURCE });
  return sandbox.window.__jsFill;
}

const ns = loadDom();
const PDF = Buffer.from("%PDF-1.7 hello").toString("base64");

// ── picking the slot ────────────────────────────────────────────────────────

test("a field that names itself a resume wins", () => {
  const found = ns.resumeUpload([upload("Cover letter"), upload("Resume/CV")]);
  assert.equal(found.label, "Resume/CV");
});

test("CV and curriculum vitae count as the same question", () => {
  for (const label of ["CV", "Curriculum Vitae", "Attach your résumé"]) {
    assert.ok(ns.resumeUpload([upload(label)]), `${label} should be a resume slot`);
  }
});

test("a lone unnamed upload is taken as the resume slot", () => {
  // Lever and some Greenhouse forms label the control only with an icon.
  assert.equal(ns.resumeUpload([upload("Attachment")]).label, "Attachment");
});

test("a lone upload that names a different document is left alone", () => {
  // This is the case worth holding: putting the resume in the transcript slot
  // is worse than leaving the slot empty, because it looks done.
  for (const label of ["Cover letter", "Transcript", "Portfolio", "Writing sample"]) {
    assert.equal(ns.resumeUpload([upload(label)]), null, label);
  }
});

test("an ambiguous pair of unnamed uploads is not guessed at", () => {
  assert.equal(ns.resumeUpload([upload("Attachment"), upload("Attachment 2")]), null);
});

test("a slot the applicant already filled is not overwritten", () => {
  const taken = upload("Resume", { files: [{ name: "theirs.pdf" }] });
  assert.equal(ns.resumeUpload([taken]), null);
});

test("a filled resume slot does not make a cover letter slot the fallback", () => {
  const taken = upload("Resume", { files: [{ name: "theirs.pdf" }] });
  assert.equal(ns.resumeUpload([taken, upload("Cover letter")]), null);
});

test("no uploads at all is null rather than a crash", () => {
  assert.equal(ns.resumeUpload([]), null);
  assert.equal(ns.resumeUpload(undefined), null);
});

// ── attaching ───────────────────────────────────────────────────────────────

test("a pdf lands and the result names it", () => {
  const found = upload("Resume");
  const result = ns.attachFile(found, { name: "Harshit_SWE.pdf", bytes: PDF });
  assert.equal(result.ok, true);
  assert.equal(result.name, "Harshit_SWE.pdf");
  assert.equal(found.input.files[0].name, "Harshit_SWE.pdf");
});

test("the form is told the field changed", () => {
  // A React form that never sees the event shows an empty slot on submit.
  const found = upload("Resume");
  ns.attachFile(found, { name: "r.pdf", bytes: PDF });
  assert.deepEqual(found.input.events, ["input", "change"]);
});

test("a field that does not accept pdf is reported, not forced", () => {
  const found = upload("Resume", { accept: ".doc,.docx" });
  const result = ns.attachFile(found, { name: "r.pdf", bytes: PDF });
  assert.equal(result.ok, false);
  assert.match(result.reason, /accepts \.doc/);
});

test("a field that accepts pdf among others is fine", () => {
  const found = upload("Resume", { accept: ".pdf,.doc,.docx" });
  assert.equal(ns.attachFile(found, { name: "r.pdf", bytes: PDF }).ok, true);
});

test("a field with no accept attribute is not second-guessed", () => {
  assert.equal(ns.attachFile(upload("Resume"), { name: "r.pdf", bytes: PDF }).ok, true);
});

test("a file the form threw away is reported as not attached", () => {
  const found = upload("Resume", { keeps: false });
  const result = ns.attachFile(found, { name: "r.pdf", bytes: PDF });
  assert.equal(result.ok, false);
  assert.match(result.reason, /did not keep/);
});

test("missing arguments fail with a reason rather than throwing", () => {
  assert.equal(ns.attachFile(null, { name: "r.pdf", bytes: PDF }).ok, false);
  assert.equal(ns.attachFile(upload("Resume"), { bytes: PDF }).ok, false);
  assert.equal(ns.attachFile(upload("Resume"), { name: "r.pdf", bytes: "!!!" }).ok, false);
});

// ── the bytes ───────────────────────────────────────────────────────────────

test("base64 round-trips through the decoder", () => {
  const bytes = ns.bytesFromBase64(PDF);
  assert.equal(Buffer.from(bytes).toString(), "%PDF-1.7 hello");
});

test("a pdf's high bytes survive", () => {
  // Latin-1 slicing is where a naive decoder corrupts a real PDF.
  const raw = Buffer.from([0x25, 0x50, 0x44, 0x46, 0xff, 0x00, 0x80, 0xfe]);
  const back = Buffer.from(ns.bytesFromBase64(raw.toString("base64")));
  assert.deepEqual([...back], [...raw]);
});

// ── filter queries for a long dropdown (found on a live Greenhouse form) ────

test("the full answer is tried first", () => {
  assert.equal(ns.searchQueries("United States")[0], "United States");
});

test("a long institution name falls back to its distinctive word", () => {
  // Greenhouse's school list says "University of Texas - Dallas", so typing
  // "The University of Texas at Dallas" filters to nothing. "Dallas" finds
  // it. Verified against a live form.
  const queries = ns.searchQueries("The University of Texas at Dallas");
  assert.equal(queries[0], "The University of Texas at Dallas");
  assert.ok(queries.includes("Dallas"), queries.join(" | "));
});

test("words every institution shares are not used as queries", () => {
  // Searching "University" returns the whole list and finds nothing useful.
  const queries = ns.searchQueries("The University of Texas at Dallas").slice(1);
  for (const dull of ["The", "university", "of", "at"]) {
    assert.ok(!queries.some((q) => q.toLowerCase() === dull.toLowerCase()), dull);
  }
});

test("longer words come before shorter ones", () => {
  const queries = ns.searchQueries("Carnegie Mellon University").slice(1);
  assert.deepEqual(queries, ["Carnegie", "Mellon"]);
});

test("a hyphenated name is split on the hyphen", () => {
  assert.ok(ns.searchQueries("University of Texas - Dallas").includes("Texas"));
});

test("a single-word answer yields just itself", () => {
  assert.deepEqual(ns.searchQueries("Yes"), ["Yes"]);
});

test("no more than a handful of queries are tried", () => {
  // Each one costs a round trip to the form's own filter.
  const long = ns.searchQueries("Indian Institute of Technology Bombay Powai Mumbai Campus");
  assert.ok(long.length <= 4, `tried ${long.length}`);
});

test("an empty answer produces no queries at all", () => {
  assert.deepEqual(ns.searchQueries(""), []);
  assert.deepEqual(ns.searchQueries("   "), []);
});

// ── a control that reformats what it was given ──────────────────────────────

test("a reformatted phone number counts as filled", () => {
  // Greenhouse rewrote "+1 (945) 396-5740" to "+1 945-396-5740". Strict
  // equality called that a rejection, so a correct number showed up as not
  // filled and would have been retyped.
  assert.equal(ns.sameValue("+1 945-396-5740", "+1 (945) 396-5740"), true);
});

test("a rewritten date separator counts as filled", () => {
  assert.equal(ns.sameValue("05/17/2027", "05-17-2027"), true);
});

test("case and spacing differences are ignored", () => {
  assert.equal(ns.sameValue("united states", "United States"), true);
});

test("a genuinely different value still fails", () => {
  assert.equal(ns.sameValue("+1 945-396-5741", "+1 (945) 396-5740"), false);
  assert.equal(ns.sameValue("Texas", "Dallas"), false);
});

test("a field truncated by maxlength counts as filled", () => {
  assert.equal(ns.sameValue("Harshit Wandha", "Harshit Wandhare"), true);
});

test("an empty control has not taken a value", () => {
  assert.equal(ns.sameValue("", "Harshit"), false);
  assert.equal(ns.sameValue("   ", "Harshit"), false);
});

test("clearing a field is a success", () => {
  assert.equal(ns.sameValue("", ""), true);
  assert.equal(ns.sameValue("leftover", ""), false);
});

// ── is this text a question, or machinery? ─────────────────────────────────

test("a real question is a plausible label", () => {
  for (const text of [
    "Are you legally authorized to work in the United States?",
    "Desired Pay",
    "County",
    "Date Available",
  ]) {
    assert.equal(ns.plausibleLabel(text), true, text);
  }
});

test("a date format hint is not a question", () => {
  // Found on a live form: the placeholder became a question with no stored
  // answer, and stopped the tab over a field that was asking nothing.
  for (const text of ["MM/DD/YYYY", "mm/dd/yyyy", "(MM/YYYY)", "YYYY-MM-DD"]) {
    assert.equal(ns.plausibleLabel(text), false, text);
  }
});

test("an instruction about using the control is not a question", () => {
  for (const text of ["Type an award and press enter", "Start typing to search", "Select one"]) {
    assert.equal(ns.plausibleLabel(text), false, text);
  }
});

test("a field name that leaked through is not a question", () => {
  for (const text of ["info.howDidYouHearAboutUs", "firstName", "candidate.email"]) {
    assert.equal(ns.plausibleLabel(text), false, text);
  }
});

test("a real question containing a capital mid-word still passes", () => {
  // "iPhone" or "McKinsey" must not be read as a camelCase identifier,
  // because a label with spaces in it is prose.
  assert.equal(ns.plausibleLabel("Do you own an iPhone?"), true);
  assert.equal(ns.plausibleLabel("Have you worked at McKinsey?"), true);
});

test("empty and absurd text is rejected", () => {
  assert.equal(ns.plausibleLabel(""), false);
  assert.equal(ns.plausibleLabel("x"), false);
  assert.equal(ns.plausibleLabel("?"), false);
  assert.equal(ns.plausibleLabel("a".repeat(200)), false);
});

test("a label that swallowed its own value is trimmed", () => {
  // A live form gave "CountryUnited States" for a picker already set, so
  // the question and the answer ran together and nothing matched it.
  assert.equal(ns.labelWithoutValue("CountryUnited States", "United States"), "Country");
});

test("a label is left alone when it does not end in the value", () => {
  assert.equal(ns.labelWithoutValue("Country", "United States"), "Country");
  assert.equal(ns.labelWithoutValue("Country", ""), "Country");
});

test("a one-character value is not stripped", () => {
  // It is as likely to be the last letter of the question as an answer.
  assert.equal(ns.labelWithoutValue("Grade A", "A"), "Grade A");
});

test("trimming ignores case, as the rendered text often differs", () => {
  assert.equal(ns.labelWithoutValue("Countryunited states", "United States"), "Country");
});

test("a snake_case field name is not a question", () => {
  // "base_query" was a search box on the careers page, not part of the
  // application at all, and it stopped the tab.
  assert.equal(ns.plausibleLabel("base_query"), false);
  assert.equal(ns.plausibleLabel("candidate_first_name"), false);
});

test("a one-word question is still a question", () => {
  for (const text of ["County", "Gender", "Pronouns", "Website"]) {
    assert.equal(ns.plausibleLabel(text), true, text);
  }
});

test("a one-word question with punctuation survives the identifier rule", () => {
  assert.equal(ns.plausibleLabel("Citizenship?"), true);
});

// ── a styled checkbox is not a hidden one ──────────────────────────────────

test("a transparent radio with a real box is still scanned", () => {
  // Ashby draws its choices in the label and makes the input itself
  // opacity 0. Treating that as hidden dropped every radio and checkbox on
  // the form, and with them the whole self-identification section.
  const el = {
    isConnected: true,
    type: "radio",
    closest: () => null,
    offsetParent: {},
    getClientRects: () => [{}],
  };
  assert.equal(ns.isScannable(el), true);
});

test("a radio the page actually removed is still skipped", () => {
  const gone = {
    isConnected: true,
    type: "radio",
    closest: () => null,
    offsetParent: null,
    getClientRects: () => [],
  };
  assert.equal(ns.isScannable(gone), false);
});

test("a radio inside a hidden container is skipped", () => {
  const el = {
    isConnected: true,
    type: "radio",
    closest: () => ({}),
    offsetParent: {},
    getClientRects: () => [{}],
  };
  assert.equal(ns.isScannable(el), false);
});

test("a detached control is never scannable", () => {
  assert.equal(ns.isScannable(null), false);
  assert.equal(ns.isScannable({ isConnected: false, type: "radio" }), false);
});
