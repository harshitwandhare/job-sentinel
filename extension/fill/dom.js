/**
 * dom.js — shared DOM helpers for the application filler.
 *
 * The one thing worth reading here is setControlValue(). Assigning
 * `input.value = x` does not fire React's listeners, so a React-rendered form
 * (Workday, Greenhouse, Microsoft's own ATS) keeps its old state and reverts
 * the field the moment it loses focus. The fix is to go through the native
 * value setter on the element prototype and then dispatch the events React
 * actually listens for. This is a correctness problem, not a timing one.
 */

"use strict";

(() => {
  const ns = (window.__jsFill = window.__jsFill || {});

  /**
   * Could this text be a question a person reads, or is it machinery?
   *
   * The last resort for naming a field is its placeholder or its name
   * attribute, and on smaller boards neither is a question. Real runs turned
   * up "MM/DD/YYYY", "Type an award and press enter" and
   * "info.howDidYouHearAboutUs". Each became a question with no stored
   * answer and stopped its tab over a field that was asking nothing.
   *
   * Rejecting them is better than naming a field badly: an unnamed field
   * reports as unmatched, which is true, rather than as an unanswerable
   * question.
   */
  function plausibleLabel(text) {
    const clean = String(text || "").trim();
    if (clean.length < 2 || clean.length > 160) return false;
    // A date or number format hint.
    if (/^[\s(]*(mm|dd|yy|yyyy|hh)\b/i.test(clean)) return false;
    // An instruction about working the control, not a question about you.
    if (/^(type|start typing|select|choose|enter|search|click|press|add)\b/i.test(clean)) {
      return false;
    }
    // A field name that leaked through. Three shapes seen on live forms:
    // camelCase, dotted ("info.howDidYouHearAboutUs") and snake_case
    // ("base_query", which was a search box, not part of the application).
    // Prose with a capital mid-word, like "an iPhone", always has spaces,
    // so requiring none of them is what keeps real questions safe.
    if (
      !/\s/.test(clean) &&
      (/[a-z][A-Z]/.test(clean) || /[._]/.test(clean)) &&
      !/[?:]/.test(clean)
    ) {
      return false;
    }
    return /[a-z]/i.test(clean);
  }

  /**
   * Drop a control's own value off the end of its label.
   *
   * A wrapping `<label>` contains the control, so reading its text picks up
   * whatever is selected inside it. A live form gave "CountryUnited States"
   * for a country picker already set: the question and the answer run
   * together, nothing matches it, and the tab stops on a field that is
   * already correct.
   */
  function labelWithoutValue(label, value) {
    const text = String(label || "").trim();
    const held = String(value || "").trim();
    // A one-character value is as likely to be the last letter of the
    // question as an answer.
    if (held.length < 2 || !text.toLowerCase().endsWith(held.toLowerCase())) return text;
    return cleanLabel(text.slice(0, text.length - held.length));
  }

  /** Collapse whitespace and drop the decoration form labels carry. */
  function cleanLabel(raw) {
    return String(raw || "")
      .replace(/\s+/g, " ")
      .replace(/\s*\*+\s*$/, "")
      .replace(/\s*\(required\)\s*$/i, "")
      .replace(/\s*required\s*$/i, "")
      .trim();
  }

  /** Visible text of an element, ignoring anything screen-reader only. */
  function visibleText(el) {
    if (!el) return "";
    const clone = el.cloneNode(true);
    clone.querySelectorAll("script, style, [aria-hidden='true']").forEach((n) => n.remove());
    return cleanLabel(clone.textContent);
  }

  /**
   * False for anything display:none, visibility:hidden, or hidden from
   * assistive tech. Deliberately not a box-size check: a field's wrapper can
   * legitimately measure zero in a flex or grid layout while the control
   * inside it is on screen and typeable.
   */
  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    if (el.closest("[hidden], [aria-hidden='true']")) return false;
    if (typeof el.checkVisibility === "function") {
      return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
    }
    return Boolean(el.offsetParent) || el.getClientRects().length > 0;
  }

  /**
   * Should this control be scanned, even if it is not itself visible?
   *
   * A radio or checkbox is very often styled by making the real input
   * transparent and drawing its label instead. Ashby does exactly that:
   * `opacity: 0` on a 24 by 24 box, with the choice drawn in the label
   * beside it. The ordinary visibility test calls that hidden, which
   * silently dropped every radio and checkbox on the form, and with them
   * the whole self-identification section: citizenship, gender, race,
   * veteran status and disability status, on every Ashby posting.
   *
   * So for a checkable control, occupying space is enough. Something the
   * page has genuinely removed is still skipped, because `display: none`
   * and `visibility: hidden` leave no box at all.
   */
  function isScannable(el) {
    if (!el || !el.isConnected) return false;
    if (el.type !== "radio" && el.type !== "checkbox") return isVisible(el);
    if (el.closest("[hidden], [aria-hidden='true']")) return false;
    const style = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    if (style && (style.display === "none" || style.visibility === "hidden")) return false;
    return Boolean(el.offsetParent) || el.getClientRects().length > 0;
  }

  /** True when the control already holds a value we should not stamp over. */
  function hasValue(el) {
    if (!el) return false;
    if (el.type === "checkbox" || el.type === "radio") return el.checked;
    return Boolean(String(el.value || "").trim());
  }

  /**
   * Set a text, textarea or select value so a React form sees the change.
   * Returns true when the control ended up holding the value we asked for.
   */
  function setControlValue(el, value) {
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, "value");
    el.focus();
    if (desc && desc.set) desc.set.call(el, value);
    else el.value = value;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
    return sameValue(el.value, value);
  }

  /**
   * Did the control end up holding what we asked for?
   *
   * Not string equality. A phone field reformats "+1 (945) 396-5740" to
   * "+1 945-396-5740" and a date field rewrites separators, and comparing
   * exactly reports those as rejected. The applicant then sees a correct
   * number flagged as not filled and retypes it, which is the one outcome
   * worse than leaving it blank.
   *
   * Letters and digits only, so formatting is ignored and a genuinely
   * different value still fails.
   */
  function sameValue(got, want) {
    const bare = (s) =>
      String(s ?? "")
        .toLowerCase()
        .replace(/[^a-z0-9]/g, "");
    const a = bare(got);
    const b = bare(want);
    if (!b) return !a;
    // A field with a maxlength keeps a prefix of what it was given.
    return a === b || (a.length > 0 && b.startsWith(a));
  }

  /**
   * Does this option answer the value we want?
   *
   * Exact first, then a prefix that ends on a word boundary, so "Master"
   * finds "Master's Degree" while "No" never lands on "None of the above".
   * A bare startsWith would, and ticking the wrong box on a yes/no question
   * is the single worst thing this code could do.
   */
  function optionMatches(optionText, want) {
    const a = cleanLabel(optionText).toLowerCase();
    const b = String(want).trim().toLowerCase();
    if (!a || !b) return false;
    if (a === b) return true;
    return a.startsWith(b) && !/[a-z0-9]/.test(a.charAt(b.length));
  }

  /** Pick the option whose text or value matches, case-insensitively. */
  function selectOption(el, value) {
    const want = String(value).trim().toLowerCase();
    const match = Array.from(el.options).find(
      (o) => optionMatches(o.textContent, want) || String(o.value).toLowerCase() === want,
    );
    if (!match) return false;
    return setControlValue(el, match.value);
  }

  /**
   * Click the choice whose label matches `value`.
   *
   * Takes the group's members explicitly. Re-querying a container would reach
   * every radio under it, and when the container is the form or the document
   * (a group with no fieldset around it) that means answering a different
   * question by accident.
   */
  function chooseRadio(members, value) {
    const want = String(value).trim().toLowerCase();
    for (const input of members) {
      const own = input.id ? document.querySelector(`label[for="${CSS.escape(input.id)}"]`) : null;
      const text = visibleText(own || input.closest("label") || input.parentElement);
      if (optionMatches(text, want)) {
        input.click();
        return input.checked;
      }
    }
    return false;
  }

  /**
   * True for text that names the control rather than the question.
   *
   * Greenhouse wires `<label for="resume">` to its **Attach** button, so the
   * obvious way to name an upload field returns "Attach" for the resume, the
   * cover letter and the transcript alike. Reading that as the question is
   * how a resume ends up in the transcript slot.
   */
  function isButtonWord(text) {
    return /^(attach|upload|choose|browse|select|add|enter manually|choose file)\b/i.test(
      String(text || "").trim(),
    );
  }

  /** Turn a control's name or id into something readable. */
  function humaniseName(raw) {
    const name = String(raw || "").trim();
    // Greenhouse's custom questions are `question_19515556008`, which names
    // nothing. Better to say "attachment" than to show a number.
    if (!name || /^question[_-]?\d+$/i.test(name)) return "";
    return cleanLabel(name.replace(/[_-]+/g, " "));
  }

  /**
   * The label block sitting above a control, the way a form reads on screen.
   *
   * Walks outward from the control and, at each level, looks only at the
   * siblings that come *before* the branch holding the control, nearest
   * first. On a Greenhouse upload that finds the `Resume/CV` block above the
   * Attach buttons.
   *
   * Preceding-only is the part that matters. Taking any sibling that merely
   * does not contain the control returns "Dropbox", because the alternative
   * upload buttons sit beside the one the input is under. Reading order is
   * what a person uses to tell which label belongs to which control, and it
   * is the only signal here that holds across ATS markup.
   */
  function labelAboveControl(el) {
    let branch = el;
    for (let depth = 0; depth < 5 && branch?.parentElement; depth += 1) {
      const parent = branch.parentElement;
      const siblings = Array.from(parent.children);
      const before = siblings.slice(0, siblings.indexOf(branch)).reverse();
      for (const sibling of before) {
        const text = visibleText(sibling);
        if (text && text.length <= 120 && !isButtonWord(text)) return text;
      }
      branch = parent;
    }
    return "";
  }

  /**
   * Every file input on the page, with something clickable to aim at.
   *
   * A resume field is almost never a visible `input[type=file]`: forms hide
   * the input and style a label or button over it, so the usual visibility
   * test would report no upload fields on a page that plainly has one. The
   * input is found regardless of its own visibility, and the target is
   * whatever the user would actually click.
   *
   * Nothing here attaches anything. Finding the fields and deciding what
   * goes in them are separate on purpose: see resumeUpload and attachFile.
   */
  function findUploads() {
    const out = [];
    for (const input of document.querySelectorAll("input[type='file']")) {
      if (input.disabled) continue;

      let label = cleanLabel(input.getAttribute("aria-label") || "");
      if (!label && input.id) {
        const own = visibleText(document.querySelector(`label[for="${CSS.escape(input.id)}"]`));
        if (!isButtonWord(own)) label = own;
      }
      if (!label) label = labelAboveControl(input);
      if (!label) label = humaniseName(input.name || input.id) || "attachment";

      const clickable = [
        input.id ? document.querySelector(`label[for="${CSS.escape(input.id)}"]`) : null,
        input.closest("label"),
        input.parentElement,
      ].find((el) => el && isVisible(el));

      out.push({
        label,
        accept: input.getAttribute("accept") || "",
        multiple: input.multiple,
        input,
        target: clickable || input,
      });
    }
    return out;
  }

  /** Decode base64 into bytes. The resume crosses as text and arrives as a file. */
  function bytesFromBase64(b64) {
    const raw = atob(String(b64));
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
    return out;
  }

  /**
   * Attach a file to an upload field found by findUploads().
   *
   * `input.files` is read-only, but it is backed by a FileList and a
   * DataTransfer can produce one, so a File built in script does land. What
   * does not work is `input.value = path`: the browser blocks it outright,
   * which is the restriction people remember and then wrongly extend to this.
   *
   * The attach is verified by reading the name back off the control. A form
   * that rejects the type leaves `files` empty, and reporting a fill that did
   * not happen is worse than reporting the failure: the applicant would send
   * an application with no resume on it and never know.
   */
  function attachFile(found, { name, bytes, type = "application/pdf" }) {
    const input = found?.input;
    if (!input) return { ok: false, reason: "no upload field" };
    if (!name) return { ok: false, reason: "no filename given" };

    const accept = String(found.accept || "").toLowerCase();
    const ext = name.includes(".") ? name.slice(name.lastIndexOf(".")).toLowerCase() : "";
    if (accept && ext && !accept.includes(ext) && !accept.includes(type)) {
      // Attaching anyway shows a validation error the applicant has to undo.
      return { ok: false, reason: `field accepts ${found.accept}, not ${ext}` };
    }

    try {
      const file = new File([bytesFromBase64(bytes)], name, { type });
      const dt = new DataTransfer();
      dt.items.add(file);
      input.files = dt.files;
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
      const landed = input.files?.[0]?.name === name;
      return landed
        ? { ok: true, name, size: file.size }
        : { ok: false, reason: "the form did not keep the file" };
    } catch (err) {
      return { ok: false, reason: err.message };
    }
  }

  /**
   * The upload field a resume belongs in, or null.
   *
   * Forms carry several uploads (resume, cover letter, transcript, portfolio)
   * and putting the resume in the transcript slot is worse than leaving it
   * empty. Only a field that names itself a resume or CV qualifies, except on
   * a form with exactly one empty upload, where there is nothing to confuse.
   */
  function resumeUpload(uploads) {
    const free = (uploads || []).filter((u) => !u.input.files?.length);
    const named = free.find((u) => /\b(resume|resumé|cv|curriculum vitae)\b/i.test(u.label));
    if (named) return named;
    const other = /\b(cover letter|transcript|portfolio|writing sample|photo|other)\b/i;
    if (free.length === 1 && !other.test(free[0].label)) return free[0];
    return null;
  }

  /**
   * Progressively shorter things to type into a filtering dropdown.
   *
   * The full answer first, because when it does match it matches exactly.
   * Then the distinctive words, longest first, dropping the ones every entry
   * in a list of institutions shares. "The University of Texas at Dallas"
   * becomes "Dallas", which is what actually finds it.
   */
  function searchQueries(value) {
    const text = String(value).trim();
    if (!text) return [];
    const common = /^(the|of|at|and|a|an|for|in|de|la|university|college|school|institute)$/i;
    const words = text
      .split(/[\s,\-–/]+/)
      .filter((w) => w.length > 2 && !common.test(w))
      .sort((a, b) => b.length - a.length);
    // Dedupe while keeping order: full answer, then best single words.
    return [...new Set([text, ...words.slice(0, 3)])];
  }

  /**
   * Click something the way a mouse does, not the way `.click()` does.
   *
   * `el.click()` dispatches a lone `click` event. react-select, which is what
   * Greenhouse builds every dropdown from, opens its menu on `mousedown` and
   * commits a choice on `mousedown` too, so a bare `.click()` does nothing at
   * all. The adapters read that as the widget refusing synthetic input and
   * reported `needs a real click` on every dropdown on the form.
   *
   * Verified on a live Greenhouse form: this sequence opens the menu
   * (`aria-expanded` false to true) and selects an option. The events are
   * untrusted, and nothing in react-select checks.
   */
  function realClick(node) {
    if (!node) return false;
    const seq = ["pointerover", "pointerenter", "pointerdown", "mousedown", "pointerup", "mouseup", "click"];
    for (const type of seq) {
      const Ctor = type.startsWith("pointer") && typeof PointerEvent === "function" ? PointerEvent : MouseEvent;
      node.dispatchEvent(
        new Ctor(type, { bubbles: true, cancelable: true, composed: true, button: 0 }),
      );
    }
    return true;
  }

  /** Press a key on an element so a widget's keydown handler sees it. */
  function pressKey(node, key) {
    if (!node) return false;
    node.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
    node.dispatchEvent(new KeyboardEvent("keyup", { key, bubbles: true, cancelable: true }));
    return true;
  }

  /**
   * Choices rendered as buttons rather than as radios.
   *
   * Ashby draws a yes/no question as two `<button>` elements with a hidden
   * checkbox behind them, so every adapter walked straight past it and the
   * work-authorisation and sponsorship questions were never scanned at all.
   *
   * `aria-pressed` is what makes this safe to detect. A toggle carries it
   * from the start, which a Submit or Next button does not, so this cannot
   * mistake the form's own controls for a question.
   */
  function toggleButtons(scope) {
    if (!scope) return [];
    return Array.from(scope.querySelectorAll("button[aria-pressed], [role='radio']")).filter(
      (b) => !b.disabled && isVisible(b) && visibleText(b),
    );
  }

  /**
   * Press the choice reading `value`, and check it took.
   *
   * Verified rather than assumed: `aria-pressed` flips to "true" on the one
   * that was chosen, so a click that the widget ignored is reported instead
   * of counted as filled.
   */
  async function pressChoice(buttons, value) {
    const want = String(value ?? "").trim();
    if (!want) return { ok: false, reason: "no value given" };
    const pick = (buttons || []).find((b) => optionMatches(visibleText(b), want));
    if (!pick) {
      const offered = (buttons || []).map((b) => visibleText(b)).join(", ");
      return { ok: false, reason: `no choice reads "${want}" (offered: ${offered})` };
    }
    realClick(pick);
    // Read back after the widget has re-rendered. Checking straight away
    // reported three correctly pressed buttons as "did not stick", because
    // aria-pressed is set by React on the next paint, not by the click.
    const chosen = await waitFor(
      () =>
        pick.getAttribute("aria-pressed") === "true" ||
        pick.getAttribute("aria-checked") === "true",
      { timeout: 1200, step: 80 },
    );
    return chosen
      ? { ok: true, value: visibleText(pick) }
      : { ok: false, reason: "the choice did not stick" };
  }

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  /** Poll until `fn()` returns something truthy, or give up. */
  async function waitFor(fn, { timeout = 2500, step = 100 } = {}) {
    const deadline = Date.now() + timeout;
    for (;;) {
      const got = fn();
      if (got) return got;
      if (Date.now() > deadline) return null;
      await sleep(step);
    }
  }

  Object.assign(ns, {
    cleanLabel,
    plausibleLabel,
    labelWithoutValue,
    optionMatches,
    visibleText,
    isVisible,
    isScannable,
    hasValue,
    setControlValue,
    sameValue,
    selectOption,
    chooseRadio,
    findUploads,
    isButtonWord,
    labelAboveControl,
    resumeUpload,
    attachFile,
    realClick,
    pressKey,
    toggleButtons,
    pressChoice,
    searchQueries,
    bytesFromBase64,
    sleep,
    waitFor,
  });
})();
