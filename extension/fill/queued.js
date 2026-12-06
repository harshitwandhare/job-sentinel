/**
 * queued.js — one pass of the filler inside a tab the apply queue opened.
 *
 * Almost the same work as `content.js`, with three differences that come from
 * the tab being one of several rather than the one the applicant is looking at:
 *
 *   1. **It does not wait for a click to fill.** The applicant already chose to
 *      run the queue. Asking again, once per tab, in a tab that is not in front
 *      of them, would be a worse experience rather than a safer one. The plan is
 *      still rendered, and still readable when they focus the tab.
 *   2. **It reports counts to the worker**, so the panel can say which rows need
 *      a human without the applicant opening each one.
 *   3. **It records every label the answer bank could not answer**, so the same
 *      question is not retyped on the next form.
 *
 * What is identical is the part that matters: it fills fields and stops. It
 * never submits, and it does not click or synthesise a click on a submit
 * control. The panel's `Ready to submit` only ever reveals the real button.
 */

"use strict";

(async () => {
  const ns = window.__jsFill;
  const DEFAULT_API_BASE = "http://127.0.0.1:8000";

  if (document.getElementById("job-sentinel-filler")) return; // already open

  function tell(message) {
    // The worker may be asleep or the row may be gone. Neither is fatal here.
    try {
      chrome.runtime.sendMessage(message).catch(() => {});
    } catch {
      /* the extension context went away with the tab */
    }
  }

  function apiBase() {
    return new Promise((resolve) => {
      chrome.storage.local.get(["apiBase"], (got) => resolve(got.apiBase || DEFAULT_API_BASE));
    });
  }

  async function post(path, body) {
    const resp = await fetch((await apiBase()) + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return resp.json();
  }

  const adapter = ns.pickAdapter();
  if (!adapter) {
    tell({ type: "tab/failed", note: "no adapter matched this page" });
    return;
  }

  const overlay = ns.createOverlay({ adapterLabel: adapter.label, onScan: () => run() });

  /**
   * Questions this form asked that the bank had no field for.
   *
   * Sent once per pass rather than per field, and only ever as a question.
   * No value is included, because the capture path must never be able to
   * write an answer into the bank. See issue 227.
   */
  async function recordGaps(rows) {
    const gaps = rows
      .filter((r) => r.unmatched)
      .map((r) => ({
        label: r.label,
        kind: r.kind,
        options: (r.field?.options || []).slice(0, 25),
        ats: adapter.id,
        url: location.href,
      }));
    if (!gaps.length) return;
    try {
      await post("/api/answers/gaps", { gaps });
    } catch {
      // An older API or a stopped server. The pass is still valid, the
      // applicant just loses the convenience of the gap being remembered.
    }
  }

  async function run() {
    if (adapter.isReviewPage()) {
      overlay.setStatus(
        "This is the review step. Read what you are about to send and submit it yourself.",
        true,
      );
      overlay.setGroups({});
      overlay.setAction("Scan again", run);
      tell({
        type: "tab/report",
        adapter: adapter.id,
        filled: 0,
        needsYou: 1,
        notFilled: 0,
        note: "review step, waiting on your submit",
      });
      return;
    }

    const fields = adapter.scan();
    if (!fields.length) {
      overlay.setStatus("No form fields on screen. Open the application step first.");
      tell({
        type: "tab/report",
        adapter: adapter.id,
        filled: 0,
        needsYou: 1,
        notFilled: 0,
        note: "no fields on this screen, it may need a click to start the application",
      });
      return;
    }

    overlay.setStatus("Asking your tracker what it knows…");
    let matches;
    try {
      matches = await post("/api/answers/match", { labels: fields.map((f) => f.label) });
    } catch (err) {
      const offline = err instanceof TypeError;
      const note = offline
        ? "Job Sentinel is not running. Start it with: job-sentinel serve"
        : `your tracker answered with an error: ${err.message}`;
      overlay.setStatus(note, true);
      tell({ type: "tab/failed", note });
      return;
    }

    const plan = fields.map((field, i) => {
      const m = matches[i] || {};
      const row = {
        field,
        label: field.label,
        kind: field.kind,
        value: null,
        why: "",
        private: Boolean(m.private),
        unmatched: false,
      };
      if (m.private) {
        row.why = m.note || "you answer this one yourself";
      } else if (!m.field_id) {
        row.why = "no stored answer for this label";
        row.unmatched = true;
      } else if (!m.value) {
        row.why = m.note || "stored, but left blank on purpose";
      } else {
        row.value = m.value;
        row.candidates = [m.value, ...(m.options || []).filter((o) => o !== m.value)];
      }
      return row;
    });

    await recordGaps(plan);

    const fillable = plan.filter((r) => r.value);
    overlay.setRows(plan);
    overlay.setCount(`${fillable.length} of ${plan.length} fields`);

    if (!fillable.length) {
      overlay.setStatus("Nothing here the bank can answer. These need you.");
      overlay.setGroups({ needsYou: plan });
      overlay.setAction("Scan again", run);
      tell({
        type: "tab/report",
        adapter: adapter.id,
        filled: 0,
        needsYou: plan.length,
        notFilled: 0,
        note: "nothing in the bank matched this form",
      });
      return;
    }

    overlay.setStatus(`Filling ${fillable.length} of ${plan.length}…`);
    overlay.setAction("Filling…", null, { disabled: true });
    await apply(plan);
  }

  /**
   * Attach the resume the routing rules picked for this posting.
   *
   * Runs after the text fields, not before. Several ATS parse an uploaded
   * resume and overwrite the form from it, and a parse is worse than the
   * answer bank: it guesses at the fields the bank already knows exactly.
   *
   * A row is returned either way, so an application that went out without a
   * resume is visible in the overlay rather than silent.
   */
  async function attachResume() {
    const found = ns.resumeUpload(ns.findUploads());
    if (!found) return null;

    let got;
    try {
      got = await chrome.runtime.sendMessage({ type: "resume/for-tab" });
    } catch (err) {
      got = { ok: false, reason: err.message };
    }
    if (!got?.ok) {
      return {
        label: found.label,
        kind: "file",
        value: null,
        why: got?.reason || "could not get the routed resume",
      };
    }

    const result = ns.attachFile(found, { name: got.name, bytes: got.bytes });
    const why = got.confident ? got.reason : `${got.reason} (check this one)`;
    return result.ok
      ? { label: found.label, kind: "file", value: got.name, why, attached: true }
      : { label: found.label, kind: "file", value: null, why: result.reason };
  }

  /**
   * Write down what this pass did.
   *
   * Nothing in the run depends on this landing, so a stopped server costs the
   * record and not the application. But without it there is no way to tell a
   * form that filled correctly from one that filled wrongly, which over a few
   * hundred applications is the difference between a tool and a liability.
   *
   * A private field's value is not sent. The receipt records that the
   * question was answered, which is all it needs to prove.
   */
  async function recordReceipt({ filled, needsYou, notFilled, resume }) {
    const row = (outcome) => (r) => ({
      label: r.label,
      outcome,
      value: r.value || "",
      reason: r.why || "",
      kind: r.kind || "text",
      private: Boolean(r.private),
    });
    try {
      await post("/api/apply/receipt", {
        url: location.href,
        title: document.title,
        ats: adapter.id,
        resume: resume?.attached ? resume.value : "",
        resume_reason: resume?.why || "",
        fields: [
          ...filled.map(row("filled")),
          ...needsYou.map(row("needs_you")),
          ...notFilled.map(row("not_filled")),
        ],
      });
    } catch {
      // An older API or a stopped server. The pass itself still stands.
    }
  }

  async function apply(plan) {
    const filled = [];
    const needsYou = [];
    const notFilled = [];

    for (const row of plan) {
      if (!row.value) {
        // A private field and an unknown field both wait on a human, and the
        // panel counts them the same way, because the applicant's next action
        // is identical: type it.
        needsYou.push(row);
        continue;
      }

      // One call for every stored wording of this answer. An adapter that
      // has to open a custom dropdown does it once rather than per wording.
      let result;
      try {
        result = await ns.fillAny(adapter, row.field, row.candidates || [row.value]);
      } catch (err) {
        result = { ok: false, reason: err.message };
      }
      if (result.ok && result.value) row.value = result.value;

      if (result.ok) {
        filled.push({ ...row, why: "" });
      } else {
        // A dropdown that only opens on a real gesture is the applicant's to
        // finish, not a failure of the run, so it is reported as such.
        const needsGesture = /real click|gesture|trusted/i.test(result.reason || "");
        const out = { ...row, value: null, why: result.reason || "not filled" };
        (needsGesture ? needsYou : notFilled).push(out);
      }
      await ns.sleep(60); // let the form's own validation settle between fields
    }

    const resume = await attachResume();
    if (resume) (resume.attached ? filled : needsYou).push(resume);

    await recordReceipt({ filled, needsYou, notFilled, resume });

    overlay.setGroups({ filled, needsYou, notFilled });
    overlay.setCount(`${filled.length} filled`);

    if (needsYou.length === 0 && notFilled.length === 0) {
      overlay.offerSubmit();
    } else if (needsYou.length) {
      overlay.setStatus(
        `${needsYou.length} ${needsYou.length === 1 ? "field needs" : "fields need"} you. ` +
          "Click one to jump to it.",
        true,
      );
      overlay.setAction("Scan again", run);
    } else {
      overlay.setStatus(
        `${notFilled.length} did not land. Check the labels against the form.`,
        true,
      );
      overlay.setAction("Scan again", run);
    }

    tell({
      type: "tab/report",
      adapter: adapter.id,
      filled: filled.length,
      needsYou: needsYou.length,
      notFilled: notFilled.length,
      resume: resume?.attached ? resume.value : "",
      note: needsYou.length
        ? needsYou
            .slice(0, 3)
            .map((r) => r.label)
            .join(", ")
        : "",
    });
  }

  await run();
})();
