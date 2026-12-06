/**
 * claude.js — the same adapters, driven by a Claude session instead of the
 * extension's overlay.
 *
 * The browser cannot call the local API from an employer's page: the API only
 * allows local origins, and widening that to every job site would mean any
 * page you visit could read your answer bank. So the network hop stays with
 * Claude. The page does DOM work only:
 *
 *   1. Claude injects this file plus the adapters from the local API.
 *   2. Claude calls __jsFill.labels(), gets the questions on screen.
 *   3. Claude posts them to /api/answers/match from the shell.
 *   4. Claude calls __jsFill.apply([...]) with the values that came back.
 *
 * Fields are addressed by index into one scan, so a value can never be typed
 * into a field matched from different text. Re-scan before every apply.
 */

"use strict";

(() => {
  const ns = window.__jsFill;
  let scanned = [];

  /** The questions on screen right now, with the adapter that read them. */
  function labels() {
    const adapter = ns.pickAdapter();
    if (adapter.isReviewPage()) {
      return { adapter: adapter.id, review: true, fields: [] };
    }
    scanned = adapter.scan();
    return {
      adapter: adapter.id,
      review: false,
      fields: scanned.map((f, i) => ({
        i,
        label: f.label,
        kind: f.kind,
        options: f.options,
      })),
    };
  }

  /**
   * Fill the fields named by index. `plan` is [{ i, value }] or
   * [{ i, candidates: [...] }]; candidates are tried in order, which is how a
   * dropdown worded differently from the stored answer still lands.
   */
  async function apply(plan) {
    const adapter = ns.pickAdapter();
    if (adapter.isReviewPage()) {
      return { review: true, results: [] };
    }
    if (!scanned.length) labels();

    const results = [];
    for (const item of plan) {
      const field = scanned[item.i];
      if (!field) {
        results.push({ i: item.i, ok: false, reason: "no field at that index" });
        continue;
      }
      const candidates = item.candidates || [item.value];
      let result;
      try {
        result = await ns.fillAny(adapter, field, candidates);
      } catch (err) {
        result = { ok: false, reason: err.message };
      }
      const used = result.ok ? (result.value ?? candidates[0]) : null;
      results.push({ i: item.i, label: field.label, ok: result.ok, value: used, reason: result.reason });
      await ns.sleep(60);
    }
    return { review: false, results };
  }

  /**
   * Where a field sits on screen, so a real click can land on it.
   *
   * Some dropdowns only open on a trusted gesture: a dispatched click is
   * marked untrusted and ignored. ``apply`` reports those rather than
   * pretending, and a session driving a real browser finishes them by
   * clicking these coordinates and typing for real.
   */
  function locate(i) {
    const field = scanned[i];
    if (!field) return null;
    field.el.scrollIntoView({ block: "center", behavior: "instant" });
    const box = field.el.getBoundingClientRect();
    return {
      i,
      label: field.label,
      kind: field.kind,
      x: Math.round(box.left + box.width / 2),
      y: Math.round(box.top + box.height / 2),
      width: Math.round(box.width),
      height: Math.round(box.height),
    };
  }

  /** The options visible right now, with coordinates, after a menu is open. */
  function openOptions() {
    const nodes = document.querySelectorAll("[role='option'], .select__option");
    return Array.from(nodes)
      .filter((o) => ns.isVisible(o))
      .slice(0, 40)
      .map((o) => {
        const box = o.getBoundingClientRect();
        return {
          text: ns.visibleText(o),
          x: Math.round(box.left + box.width / 2),
          y: Math.round(box.top + box.height / 2),
        };
      });
  }

  /**
   * The upload fields on this page, with somewhere to click.
   *
   * This reports only. ``attachResume`` fills the resume slot; the
   * coordinates are here for every other upload, which the applicant
   * attaches through the browser's own picker.
   */
  function uploads() {
    return ns.findUploads().map((found) => {
      const box = found.target.getBoundingClientRect();
      return {
        label: found.label,
        accept: found.accept,
        multiple: found.multiple,
        attached: found.input.files?.length > 0,
        x: Math.round(box.left + box.width / 2),
        y: Math.round(box.top + box.height / 2),
      };
    });
  }

  /**
   * Attach a resume the session fetched from the local API.
   *
   * The bytes arrive as base64 because that is what survives a
   * javascript_tool call. The page still never talks to the API itself.
   */
  function attachResume(name, base64) {
    const found = ns.resumeUpload(ns.findUploads());
    if (!found) return { ok: false, reason: "no empty resume upload field on this page" };
    const result = ns.attachFile(found, { name, bytes: base64 });
    return { ...result, label: found.label };
  }

  /**
   * The value a scanned field holds right now.
   *
   * By index into the scan, not by looking at what is on screen at some
   * coordinates. ``document.elementFromPoint`` returns whatever is nearest
   * the viewer, which is the overlay whenever the overlay is in the way,
   * and then every read comes back empty.
   */
  function valueAt(i) {
    const field = scanned[i];
    if (!field || !field.el) return "";
    const el = field.el.matches?.("input, textarea, select")
      ? field.el
      : field.el.querySelector?.("input, textarea, select");
    return el && ns.hasValue(el) ? String(el.value ?? "") : "";
  }

  /** Empty a scanned field, scoped to the control rather than the keyboard. */
  function clearAt(i) {
    const field = scanned[i];
    if (!field || !field.el) return false;
    const el = field.el.matches?.("input, textarea")
      ? field.el
      : field.el.querySelector?.("input, textarea");
    if (!el) return false;
    ns.setControlValue(el, "");
    return true;
  }

  Object.assign(ns, {
    labels,
    apply,
    locate,
    openOptions,
    uploads,
    attachResume,
    valueAt,
    clearAt,
  });
})();
