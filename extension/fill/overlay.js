/**
 * overlay.js — the filler's widget, in a shadow root so no application
 * stylesheet can reach it and it cannot leak styles back into the page.
 *
 * Two clicks, deliberately. "Find fields" shows a plan: every label on screen,
 * what would go into it, and why anything was skipped. Nothing is typed until
 * "Fill these". The applicant reads the plan first, and always presses submit
 * themselves.
 *
 * After a fill the result is grouped rather than listed flat. On a long Workday
 * form a flat list of forty rows buries the only thing that matters, which is
 * the handful of fields still waiting on a human. So:
 *
 *   Needs you   expanded, and the list the applicant works through.
 *   Not filled  expanded, with the adapter's own reason.
 *   Filled      collapsed behind a count. Nobody reads forty green rows.
 *
 * `Ready to submit` appears only when nothing needs a human. It scrolls the
 * form's own submit control into view and marks it. It does not click it, and
 * there is no code path in this file that dispatches a click to a submit
 * control. The applicant presses the real button on the real form.
 */

"use strict";

(() => {
  const ns = window.__jsFill;

  const CSS = `
  :host { all: initial; }
  .panel {
    position: fixed; right: 16px; bottom: 16px; z-index: 2147483647;
    width: 360px; max-height: 76vh; display: flex; flex-direction: column;
    font: 13px/1.45 ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif;
    color: #111827; background: #fff; border: 1px solid #d1d5db; border-radius: 10px;
    box-shadow: 0 10px 30px rgba(0,0,0,.18);
  }
  header { display: flex; align-items: center; gap: 8px; padding: 10px 12px;
    border-bottom: 1px solid #e5e7eb; cursor: grab; user-select: none;
    touch-action: none; }
  header.dragging { cursor: grabbing; }
  .panel.collapsed { max-height: none; }
  .panel.collapsed .tally,
  .panel.collapsed .body,
  .panel.collapsed footer { display: none; }
  .panel.collapsed header { border-bottom: 0; }
  header button.icon { border: 0; background: none; cursor: pointer;
    color: #6b7280; font-size: 15px; line-height: 1; padding: 2px 5px;
    border-radius: 5px; }
  header button.icon:hover { background: #f3f4f6; color: #111827; }
  header button.fold { margin-left: auto; }
  /* The way back after a close. Deliberately small, and in the same corner
     the panel was in, so it is where the eye already is. */
  .reopen {
    position: fixed; right: 16px; bottom: 16px; z-index: 2147483647;
    border: 1px solid #d1d5db; border-radius: 999px; background: #111827;
    color: #fff; cursor: pointer; padding: 8px 14px; font-weight: 600;
    font: 600 12px/1 ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif;
    box-shadow: 0 6px 18px rgba(0,0,0,.22);
  }
  header strong { font-size: 13px; font-weight: 650; }
  header .who { color: #6b7280; font-size: 11px; }
  header button.x { margin-left: auto; border: 0; background: none; cursor: pointer;
    color: #6b7280; font-size: 16px; line-height: 1; padding: 2px 4px; }
  .tally { display: flex; gap: 6px; padding: 8px 12px 0; flex-wrap: wrap; }
  .chip { font-size: 11px; font-weight: 600; border-radius: 999px; padding: 2px 8px;
    border: 1px solid transparent; }
  .chip.ok { color: #065f46; background: #ecfdf5; border-color: #a7f3d0; }
  .chip.you { color: #92400e; background: #fffbeb; border-color: #fde68a; }
  .chip.no { color: #991b1b; background: #fef2f2; border-color: #fecaca; }
  .body { overflow: auto; padding: 10px 12px; }
  .status { color: #374151; }
  .status.warn { color: #92400e; background: #fffbeb; border: 1px solid #fde68a;
    border-radius: 6px; padding: 8px 10px; }
  .status.good { color: #065f46; background: #ecfdf5; border: 1px solid #a7f3d0;
    border-radius: 6px; padding: 8px 10px; }
  section { margin-top: 10px; }
  section > button.head { display: flex; align-items: center; gap: 6px; width: 100%;
    border: 0; background: none; cursor: pointer; font: inherit; font-weight: 650;
    color: #374151; padding: 6px 0; text-align: left; }
  section > button.head .n { color: #6b7280; font-weight: 500; }
  section > button.head .caret { margin-left: auto; color: #9ca3af; font-size: 11px; }
  ul { list-style: none; margin: 0; padding: 0; }
  li { padding: 7px 0; border-top: 1px solid #f3f4f6; }
  li.click { cursor: pointer; }
  li.click:hover .lbl { text-decoration: underline; }
  .lbl { font-weight: 600; }
  .val { color: #065f46; word-break: break-word; }
  .why { color: #6b7280; }
  .kind { color: #9ca3af; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }
  .hint { color: #6b7280; font-size: 11px; margin-top: 4px; }
  footer { display: flex; gap: 8px; align-items: center; padding: 10px 12px;
    border-top: 1px solid #e5e7eb; }
  button.go { border: 0; border-radius: 6px; padding: 7px 12px; cursor: pointer;
    font: inherit; font-weight: 600; background: #111827; color: #fff; }
  button.go[disabled] { background: #9ca3af; cursor: default; }
  button.go.ready { background: #047857; }
  footer .count { margin-left: auto; color: #6b7280; font-size: 11px; }
  @media (prefers-color-scheme: dark) {
    .panel { color: #e5e7eb; background: #111827; border-color: #374151; }
    header, footer { border-color: #1f2937; }
    li { border-color: #1f2937; }
    .status { color: #d1d5db; }
    .status.warn { color: #fde68a; background: #27220f; border-color: #78350f; }
    .status.good { color: #6ee7b7; background: #06231a; border-color: #065f46; }
    .why, .kind, .hint { color: #9ca3af; }
    .val { color: #6ee7b7; }
    section > button.head { color: #d1d5db; }
    button.go { background: #e5e7eb; color: #111827; }
    button.go.ready { background: #34d399; color: #04231a; }
  }`;

  /**
   * Words a submit control uses, in the order we prefer them.
   *
   * Matched against visible text, never a selector, for the same reason the
   * adapters match labels that way: selectors rot on every ATS redeploy and
   * the words the applicant reads do not. "Save" and "Next" are deliberately
   * absent, because a step control is not a submit control and marking one as
   * the end of the application would be a lie.
   */
  const SUBMIT_WORDS = [
    "submit application",
    "submit my application",
    "submit & continue",
    "submit",
    "send application",
    "apply now",
  ];

  /** The form's own submit control, or null. Read-only: nothing is clicked. */
  function findSubmitControl() {
    const cands = [...document.querySelectorAll('button, input[type="submit"], [role="button"]')];
    for (const word of SUBMIT_WORDS) {
      for (const el of cands) {
        const text = (el.innerText || el.value || el.getAttribute("aria-label") || "")
          .trim()
          .toLowerCase();
        if (!text || text.length > 40) continue;
        if (text === word || text.startsWith(word)) {
          const box = el.getBoundingClientRect();
          if (box.width > 0 && box.height > 0) return el;
        }
      }
    }
    return null;
  }

  /** Scroll a field or control into view and ring it, so the eye finds it. */
  function reveal(el) {
    if (!el || !el.scrollIntoView) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    const prev = el.style.outline;
    el.style.outline = "3px solid #f59e0b";
    el.style.outlineOffset = "2px";
    setTimeout(() => {
      el.style.outline = prev;
    }, 2200);
  }

  function createOverlay({ adapterLabel, onScan, onApply, onClose }) {
    const host = document.createElement("div");
    host.id = "job-sentinel-filler";
    const root = host.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>${CSS}</style>
      <div class="panel">
        <header title="Drag to move">
          <strong>Job Sentinel</strong>
          <span class="who">${adapterLabel}</span>
          <button class="icon fold" title="Hide the details">&minus;</button>
          <button class="icon x" title="Close. A small button brings it back.">&times;</button>
        </header>
        <div class="tally"></div>
        <div class="body"><div class="status"></div><div class="groups"></div></div>
        <footer>
          <button class="go"></button>
          <span class="count"></span>
        </footer>
      </div>`;
    document.documentElement.appendChild(host);

    const statusEl = root.querySelector(".status");
    const tallyEl = root.querySelector(".tally");
    const groupsEl = root.querySelector(".groups");
    const goEl = root.querySelector("button.go");
    const countEl = root.querySelector(".count");

    const panel = root.querySelector(".panel");
    const header = root.querySelector("header");
    const foldEl = root.querySelector("button.fold");

    /**
     * Collapse to just the title bar, and back.
     *
     * Hiding it is not the same as closing it: the panel keeps its place and
     * its contents, so a form can be read underneath without losing what the
     * run found.
     */
    let collapsed = false;
    function setCollapsed(next) {
      collapsed = next;
      panel.classList.toggle("collapsed", collapsed);
      foldEl.innerHTML = collapsed ? "&plus;" : "&minus;";
      foldEl.title = collapsed ? "Show the details" : "Hide the details";
    }
    foldEl.addEventListener("click", () => setCollapsed(!collapsed));

    /**
     * Drag the panel anywhere by its title bar.
     *
     * Pointer events rather than mouse events, so a trackpad or a touch
     * screen works too, and capture so a fast drag that leaves the header
     * does not drop the panel mid-move. Switching to top and left on the
     * first drag is what lets it leave its corner at all.
     */
    let drag = null;
    header.addEventListener("pointerdown", (event) => {
      if (event.target.closest("button")) return; // the buttons are not a handle
      const box = panel.getBoundingClientRect();
      drag = { dx: event.clientX - box.left, dy: event.clientY - box.top };
      panel.style.right = "auto";
      panel.style.bottom = "auto";
      panel.style.left = `${box.left}px`;
      panel.style.top = `${box.top}px`;
      header.classList.add("dragging");
      header.setPointerCapture(event.pointerId);
      event.preventDefault();
    });
    header.addEventListener("pointermove", (event) => {
      if (!drag) return;
      const box = panel.getBoundingClientRect();
      // Kept on screen. A panel dragged off the edge cannot be dragged back.
      const maxLeft = Math.max(0, window.innerWidth - box.width);
      const maxTop = Math.max(0, window.innerHeight - box.height);
      panel.style.left = `${Math.min(Math.max(0, event.clientX - drag.dx), maxLeft)}px`;
      panel.style.top = `${Math.min(Math.max(0, event.clientY - drag.dy), maxTop)}px`;
    });
    const endDrag = (event) => {
      if (!drag) return;
      drag = null;
      header.classList.remove("dragging");
      try {
        header.releasePointerCapture(event.pointerId);
      } catch {
        /* the pointer was already gone */
      }
    };
    header.addEventListener("pointerup", endDrag);
    header.addEventListener("pointercancel", endDrag);

    /**
     * Close to a small button rather than to nothing.
     *
     * Closing used to remove the host from the document, and the only way
     * back was to run the whole pass again. Now the panel is detached and a
     * pill takes its place, so reopening restores exactly what was there.
     */
    let reopenHost = null;
    function close() {
      if (!host.isConnected) return;
      host.remove();
      reopenHost = document.createElement("div");
      reopenHost.id = "job-sentinel-reopen";
      const reopenRoot = reopenHost.attachShadow({ mode: "open" });
      reopenRoot.innerHTML =
        `<style>${CSS}</style><button class="reopen">Job Sentinel</button>`;
      reopenRoot.querySelector("button").addEventListener("click", reopen);
      document.documentElement.appendChild(reopenHost);
      onClose?.();
    }
    function reopen() {
      reopenHost?.remove();
      reopenHost = null;
      if (!host.isConnected) document.documentElement.appendChild(host);
    }
    root.querySelector("button.x").addEventListener("click", close);

    function setStatus(text, tone = "") {
      statusEl.textContent = text;
      // `true` kept working as "warn" so the single-tab path needs no change.
      const cls = tone === true ? "warn" : tone;
      statusEl.className = cls ? `status ${cls}` : "status";
    }

    function rowItem(row, { clickable }) {
      const li = document.createElement("li");
      if (clickable && row.field?.el) {
        li.className = "click";
        li.title = "Show me this field";
        li.addEventListener("click", () => reveal(row.field.el));
      }

      const lbl = document.createElement("div");
      lbl.className = "lbl";
      lbl.textContent = row.label;
      li.appendChild(lbl);

      const detail = document.createElement("div");
      detail.className = row.value ? "val" : "why";
      detail.textContent = row.value ? row.value : row.why;
      li.appendChild(detail);

      if (row.kind) {
        const kind = document.createElement("div");
        kind.className = "kind";
        kind.textContent = row.kind;
        li.appendChild(kind);
      }
      return li;
    }

    /** One collapsible group. `open` decides the initial state, not the style. */
    function group(title, rows, { open, clickable }) {
      if (!rows.length) return null;
      const sec = document.createElement("section");
      const head = document.createElement("button");
      head.className = "head";
      head.innerHTML = `<span>${title}</span><span class="n">${rows.length}</span>
        <span class="caret"></span>`;
      const ul = document.createElement("ul");
      for (const row of rows) ul.appendChild(rowItem(row, { clickable }));

      let shown = open;
      const paint = () => {
        ul.style.display = shown ? "" : "none";
        head.querySelector(".caret").textContent = shown ? "hide" : "show";
      };
      head.addEventListener("click", () => {
        shown = !shown;
        paint();
      });
      paint();

      sec.appendChild(head);
      sec.appendChild(ul);
      return sec;
    }

    /**
     * Render the result split by what the applicant has to do about it.
     *
     * A row the bank marks private belongs in `needs you` even though the
     * filler behaved correctly by skipping it. Putting it under `filled`
     * because nothing went wrong is how a required field reaches a recruiter
     * empty.
     */
    function setGroups({ filled = [], needsYou = [], notFilled = [] }) {
      groupsEl.replaceChildren();
      const secs = [
        group("Needs you", needsYou, { open: true, clickable: true }),
        group("Not filled", notFilled, { open: true, clickable: true }),
        group("Filled", filled, { open: false, clickable: true }),
      ].filter(Boolean);
      for (const s of secs) groupsEl.appendChild(s);

      tallyEl.replaceChildren();
      const chips = [
        ["ok", `${filled.length} filled`],
        ["you", `${needsYou.length} need you`],
        ["no", `${notFilled.length} not filled`],
      ];
      for (const [cls, text] of chips) {
        const span = document.createElement("span");
        span.className = `chip ${cls}`;
        span.textContent = text;
        tallyEl.appendChild(span);
      }
    }

    /** Flat list, for the plan shown before anything is typed. */
    function setRows(rows) {
      groupsEl.replaceChildren();
      tallyEl.replaceChildren();
      const ul = document.createElement("ul");
      for (const row of rows) ul.appendChild(rowItem(row, { clickable: true }));
      groupsEl.appendChild(ul);
    }

    function setAction(text, handler, { disabled = false, ready = false } = {}) {
      goEl.textContent = text;
      goEl.disabled = disabled;
      goEl.className = ready ? "go ready" : "go";
      goEl.onclick = handler || null;
    }

    function setCount(text) {
      countEl.textContent = text;
    }

    /**
     * Offer to point at the form's own submit control.
     *
     * The button reveals and rings the real control. Pressing it does not send
     * the application. The applicant then presses the control itself, which is
     * the only thing that does.
     */
    function offerSubmit() {
      const control = findSubmitControl();
      if (!control) {
        setStatus(
          "Everything the bank could answer is in. No submit button found on this step, so " +
            "move to the next step or submit it yourself.",
          "good",
        );
        setAction("Scan again", onScan);
        return false;
      }
      setStatus(
        "Everything the bank could answer is in, and nothing is waiting on you. Read the " +
          "form, then press its own submit button. This panel will not press it for you.",
        "good",
      );
      setAction("Show me the submit button", () => reveal(control), { ready: true });
      return true;
    }

    setAction("Find fields", onScan);
    setStatus("Nothing typed yet. Find the fields first.");

    return {
      host,
      close,
      reopen,
      setCollapsed,
      setStatus,
      setRows,
      setGroups,
      setAction,
      setCount,
      offerSubmit,
      findSubmitControl,
      reveal,
      onApply,
    };
  }

  ns.createOverlay = createOverlay;
  ns.findSubmitControl = findSubmitControl;
  ns.reveal = reveal;
})();
