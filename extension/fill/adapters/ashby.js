/**
 * ashby.js — adapter for Ashby-hosted applications.
 *
 * Ashby wraps every question in a `_fieldEntry` container holding one label.
 * Text fields also carry a proper `label[for]`, so those are easy. The catch
 * is that a container often holds extra controls belonging to sub-questions:
 * the SMS and WhatsApp consent radios sit inside the Phone entry. Reading the
 * container label for those would answer "do you consent" with a phone number.
 *
 * So a container label is claimed by the first control that uses it, and every
 * later control in the same container falls back to its own name. A field
 * named `smsConsent` will not match the bank, which is the right outcome: it
 * is reported as unanswered instead of guessed.
 *
 * Verified against a live Ashby form on 2026-11-03.
 */

"use strict";

(() => {
  const ns = window.__jsFill;
  const { cleanLabel, visibleText, isVisible, isScannable, hasValue } = ns;
  const { setControlValue, selectOption, chooseRadio, optionMatches, sleep } = ns;
  const { toggleButtons, pressChoice } = ns;

  const NEEDS_REAL_CLICK = "needs a real click: this dropdown ignores synthetic input";

  const ENTRY = "[class*='_fieldEntry'], .ashby-application-form-field-entry";
  const CONTROLS =
    "input:not([type='hidden']):not([type='file']):not([type='submit']), textarea, select";
  const CHECKABLE = "input[type='radio'], input[type='checkbox']";

  function ownLabel(el) {
    if (el.id) {
      const tag = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (tag) return visibleText(tag);
    }
    return cleanLabel(el.getAttribute("aria-label") || "");
  }

  /**
   * The question a group of choices is asking.
   *
   * Ashby puts the question in a `<label>` as the first child of the
   * fieldset, with no `for` attribute, and wires a separate `label[for]` to
   * every option. Reading the first label found therefore gives "Yes" or
   * "Male" instead of the question, which is how an entire demographic
   * section came back unusable.
   *
   * Verified against a live Ashby form on 2026-12-06: Gender, Race, Veteran
   * Status, work authorisation and three preference checklists all resolve.
   */
  /** The text of one choice, from the label wired to it. */
  function optionLabel(input) {
    const own = input.id ? document.querySelector(`label[for="${CSS.escape(input.id)}"]`) : null;
    return visibleText(own || input.closest("label") || input.parentElement);
  }

  function groupQuestion(group, members) {
    const own = new Set(members.map((m) => m.id).filter(Boolean));
    for (const label of group.querySelectorAll("label")) {
      const points = label.getAttribute("for");
      if (points && own.has(points)) continue; // this one names a choice
      const text = visibleText(label);
      if (text) return text;
    }
    return "";
  }

  function kindOf(el) {
    if (el.getAttribute("role") === "combobox") return "combobox";
    if (el.tagName === "SELECT") return "select";
    if (el.tagName === "TEXTAREA") return "textarea";
    return "text";
  }

  /**
   * Fill an Ashby dropdown, or say honestly that it cannot.
   *
   * Same caveat as Greenhouse: a widget that only opens on a trusted gesture
   * cannot be driven by dispatched events. Verify, then report.
   */
  async function fillCombobox(input, value) {
    input.focus();
    setControlValue(input, value);
    await sleep(150);

    const listbox = document.querySelector("[role='listbox']");
    const options = listbox
      ? Array.from(listbox.querySelectorAll("[role='option']")).filter(isVisible)
      : [];
    if (!options.length) {
      setControlValue(input, "");
      return { ok: false, reason: NEEDS_REAL_CLICK };
    }

    const pick = options.find((o) => optionMatches(visibleText(o), value));
    if (!pick) {
      setControlValue(input, "");
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      return { ok: false, reason: `no option reads "${value}"` };
    }

    pick.click();
    await sleep(150);
    if (input.value && !document.querySelector("[class*='selectedValue'], [class*='singleValue']")) {
      setControlValue(input, "");
      return { ok: false, reason: NEEDS_REAL_CLICK };
    }
    return { ok: true };
  }

  ns.registerAdapter({
    id: "ashby",
    label: "Ashby",

    matches(location) {
      if (/(^|\.)ashbyhq\.com$/.test(location.hostname)) return true;
      return Boolean(document.querySelector(".ashby-application-form-field-entry"));
    },

    isReviewPage() {
      return false;
    },

    scan() {
      const out = [];
      const seenGroups = new Set();

      for (const entry of document.querySelectorAll(ENTRY)) {
        if (!isVisible(entry)) continue;
        const entryLabel = visibleText(entry.querySelector("label"));
        let claimed = false;

        for (const el of entry.querySelectorAll(CONTROLS)) {
          if (!isScannable(el) || el.disabled || el.readOnly) continue;

          if (el.type === "radio" || el.type === "checkbox") {
            const group = el.closest("fieldset") || entry;
            // Grouped by the fieldset, not by the name attribute. A radio
            // group shares one name, but Ashby gives every checkbox in a
            // multi-select its own, so keying on the name reported one
            // question per tick box: "Student Group/Club Membership" came
            // back nine times.
            if (seenGroups.has(group)) continue;
            seenGroups.add(group);
            const members = Array.from(group.querySelectorAll(CHECKABLE)).filter(
              (m) => m.type === el.type && isScannable(m) && !m.disabled,
            );
            if (!members.length) continue;
            // The question, not the first option. Ashby names a group with
            // a UUID and wires label[for] to each choice, so "Gender" came
            // back as "Male" and the whole demographic section was either
            // mislabelled or skipped. The question is the label in the
            // fieldset that does not point at one of the group's own inputs.
            const label = groupQuestion(group, members) || (claimed ? "" : entryLabel);
            claimed = true;
            if (!label) continue;
            out.push({
              label,
              kind: el.type,
              el: entry,
              // The choice is in the label wired to that input, not in the
              // input's own wrapper, which on Ashby holds nothing readable
              // and made every option come back as an empty string.
              options: members.map((m) => optionLabel(m)),
              members,
            });
            continue;
          }

          const label = ownLabel(el) || (claimed ? cleanLabel(el.name || "") : entryLabel);
          if (!label) continue;
          claimed = true;
          out.push({
            label,
            kind: kindOf(el),
            el,
            options:
              el.tagName === "SELECT" ? Array.from(el.options).map((o) => visibleText(o)) : [],
            members: [],
          });
        }

        // A question whose choices are buttons. Nothing above sees it: the
        // real input is a hidden checkbox and the two things a person
        // clicks are <button> elements.
        if (!claimed) {
          const buttons = toggleButtons(entry);
          if (buttons.length >= 2 && entryLabel) {
            out.push({
              label: entryLabel,
              kind: "buttons",
              el: entry,
              options: buttons.map((b) => visibleText(b)),
              members: buttons,
            });
          }
        }
      }
      return out;
    },

    async fill(field, value) {
      if (field.kind === "buttons") {
        return pressChoice(field.members, value);
      }
      if (field.kind === "radio" || field.kind === "checkbox") {
        return chooseRadio(field.members, value)
          ? { ok: true }
          : { ok: false, reason: `no choice reads "${value}"` };
      }
      if (hasValue(field.el)) return { ok: false, reason: "already filled" };
      if (field.kind === "combobox") return fillCombobox(field.el, value);
      if (field.kind === "select") {
        return selectOption(field.el, value)
          ? { ok: true }
          : { ok: false, reason: `no option reads "${value}"` };
      }
      return setControlValue(field.el, value)
        ? { ok: true }
        : { ok: false, reason: "the field rejected the value" };
    },
  });
})();
