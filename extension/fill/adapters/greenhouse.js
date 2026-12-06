/**
 * greenhouse.js — adapter for Greenhouse-hosted applications.
 *
 * Greenhouse ships no <select> elements at all. Every dropdown, including
 * Country, Location and each custom question, is a react-select combobox:
 * an `input[role=combobox].select__input` whose label lives on a separate
 * element referenced by aria-labelledby. Typing into one filters the list but
 * commits nothing, so the value disappears on blur unless an option is
 * clicked. That is the whole reason this adapter exists.
 *
 * Verified against a live Greenhouse form on 2026-11-03: 24 controls, every
 * one labelled through `label[for]` or aria-labelledby.
 */

"use strict";

(() => {
  const ns = window.__jsFill;
  const { cleanLabel, visibleText, isVisible, isScannable, hasValue } = ns;
  const { setControlValue, chooseRadio, optionMatches, sleep, realClick, pressKey } = ns;
  const { searchQueries, waitFor } = ns;

  const NEEDS_REAL_CLICK = "needs a real click: this dropdown ignores synthetic input";

  const COMBO = "input[role='combobox']";
  const CONTROLS = [
    "input:not([type='hidden']):not([type='file']):not([type='submit']):not([type='button'])",
    "textarea",
    "select",
  ].join(", ");

  function labelFor(el) {
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const text = by
        .split(/\s+/)
        .map((id) => visibleText(document.getElementById(id)))
        .filter(Boolean)
        .join(" ");
      if (text) return text;
    }
    if (el.id) {
      const tag = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (tag) return visibleText(tag);
    }
    return cleanLabel(el.getAttribute("aria-label") || "");
  }

  /**
   * The options belonging to one combobox, wherever the menu was rendered.
   *
   * react-select ids every option after the control it belongs to, which is
   * the only reliable way to tell them apart: the menu may be portalled to
   * `document.body`, and a Greenhouse form has several open-able listboxes
   * including the phone country picker, whose 246 countries used to be read
   * as this control's options.
   */
  function optionsFor(input) {
    const own = Array.from(document.querySelectorAll(`[id^="react-select-${input.id}-option"]`));
    if (own.length) return own;
    const menu = input.getAttribute("aria-controls")
      ? document.getElementById(input.getAttribute("aria-controls"))
      : input.closest(".select-shell, .field-wrapper")?.querySelector("[role='listbox']");
    return menu
      ? Array.from(menu.querySelectorAll("[role='option'], .select__option")).filter(isVisible)
      : [];
  }

  /**
   * What this control currently shows as its chosen value or values.
   *
   * Some Greenhouse questions accept more than one answer and render each as
   * a removable chip rather than a single value. Looking only for the
   * single-value node reported those as unfilled while the choice was
   * plainly on screen, so the applicant would have been sent to re-answer a
   * question that was already answered.
   */
  function chosenValues(input) {
    const shell = input.closest(".select-shell, .field-wrapper, [class*='select__control']");
    if (!shell) return [];
    const nodes = shell.querySelectorAll(
      "[class*='singleValue'], .select__single-value, [class*='multiValue'], .select__multi-value",
    );
    return Array.from(nodes)
      .map((n) => visibleText(n))
      .filter(Boolean);
  }

  /**
   * Fill one of Greenhouse's dropdowns.
   *
   * Every one is a react-select combobox, and react-select opens its menu on
   * **mousedown** and commits a choice on mousedown too. `element.click()`
   * dispatches no mousedown, so the adapter used to see nothing happen and
   * concluded the widget was rejecting synthetic events as untrusted. It was
   * not. It had never been asked.
   *
   * Verified on a live Greenhouse form on 2026-12-06: this sequence opens the
   * menu and selects an option, and the choice is still shown afterwards.
   * Eight fields on that form, including work authorisation and sponsorship,
   * went from `needs a real click` to filled.
   *
   * It still verifies rather than assumes. A dropdown whose value does not
   * read back is reported as unfilled, because a wrong answer sitting in a
   * form the applicant has been told is done is worse than a blank one.
   */
  async function fillCombobox(input, candidates) {
    const wants = (Array.isArray(candidates) ? candidates : [candidates])
      .map((c) => String(c ?? "").trim())
      .filter(Boolean);
    if (!wants.length) return { ok: false, reason: "no value given" };

    // Start from a closed, empty control. A half-open menu with a stale
    // filter in it is why a second attempt used to behave differently from
    // the first.
    pressKey(input, "Escape");
    setControlValue(input, "");
    input.blur();
    await sleep(120);

    input.focus();
    realClick(input);

    // Not a fixed wait. School and Discipline fetch their lists, and on a
    // live form School took about 600ms to open where Degree took none. A
    // 250ms sleep read the slow ones as refusing to open at all.
    const opened = await waitFor(() => input.getAttribute("aria-expanded") === "true", {
      timeout: 2000,
    });
    if (!opened) return { ok: false, reason: NEEDS_REAL_CLICK };

    const matchAny = () => {
      const options = optionsFor(input);
      for (const want of wants) {
        const hit = options.find((o) => optionMatches(visibleText(o), want));
        if (hit) return hit;
      }
      return null;
    };

    // Every wording is checked against one open menu. Reopening the control
    // per wording is correct and unusably slow: eight dropdowns times five
    // stored wordings took minutes on a live Greenhouse form.
    await waitFor(() => optionsFor(input).length, { timeout: 1200 });
    let pick = matchAny();
    let offered = optionsFor(input);

    // Nothing on screen matches, so narrow the list. The queries get shorter
    // because a whole stored answer can match nothing: Greenhouse's school
    // list reads "University of Texas - Dallas" where the bank reads "The
    // University of Texas at Dallas", and "Dallas" is what finds it.
    if (!pick) {
      const queries = [...new Set(wants.flatMap((w) => searchQueries(w)))].slice(0, 5);
      for (const query of queries) {
        setControlValue(input, query);
        // A keystroke can trigger a request, so poll rather than guess.
        await waitFor(() => matchAny() || optionsFor(input).length, { timeout: 900 });
        const options = optionsFor(input);
        if (options.length) offered = options;
        pick = matchAny();
        if (pick) break;
      }
    }

    if (!pick) {
      setControlValue(input, "");
      pressKey(input, "Escape");
      const sample = offered
        .slice(0, 4)
        .map((o) => visibleText(o))
        .join(", ");
      return {
        ok: false,
        reason: sample
          ? `no option reads "${wants[0]}" (offered: ${sample})`
          : NEEDS_REAL_CLICK,
      };
    }

    const wanted = visibleText(pick);
    realClick(pick);
    await sleep(250);

    // Scoped to this control. A page-wide look for a chosen value finds some
    // other dropdown's and reports a fill that never happened.
    // A chip reads "Other - Provide additional detail" where the option read
    // "Other", so a prefix match either way counts as the same choice.
    const shown = chosenValues(input);
    const committed = shown.some((s) => optionMatches(s, wanted) || optionMatches(wanted, s));
    if (!committed) {
      setControlValue(input, "");
      pressKey(input, "Escape");
      return { ok: false, reason: NEEDS_REAL_CLICK };
    }
    return { ok: true, value: wanted };
  }

  ns.registerAdapter({
    id: "greenhouse",
    label: "Greenhouse",

    matches(location) {
      if (/(^|\.)greenhouse\.io$/.test(location.hostname)) return true;
      // Companies embed the same form on their own domain, so fall back to
      // the markup rather than keeping a list of customer hostnames.
      return Boolean(
        document.querySelector("input.select__input[role='combobox']") &&
          document.querySelector("#first_name, #last_name"),
      );
    },

    isReviewPage() {
      // Greenhouse is a single page with a submit button at the bottom. There
      // is no review step to halt on, and this adapter never clicks submit.
      return false;
    },

    scan() {
      const out = [];
      const seen = new Set();
      for (const el of document.querySelectorAll(CONTROLS)) {
        if (!isScannable(el) || el.disabled || el.readOnly) continue;
        const label = labelFor(el);
        if (!label) continue;

        if (el.type === "radio" || el.type === "checkbox") {
          const name = el.name || el.id;
          if (seen.has(name)) continue;
          seen.add(name);
          const group = el.closest("fieldset, [role='radiogroup'], [role='group']");
          const scope = group || el.form || document.body;
          const members = el.name
            ? Array.from(scope.querySelectorAll(`input[name="${CSS.escape(el.name)}"]`))
            : [el];
          const legend = group && group.querySelector("legend");
          out.push({
            label: legend ? visibleText(legend) : label,
            kind: el.type,
            el: scope,
            options: members.map((m) => labelFor(m)).filter(Boolean),
            members,
          });
          continue;
        }

        const combo = el.matches(COMBO);
        out.push({
          label,
          kind: combo ? "combobox" : el.tagName === "TEXTAREA" ? "textarea" : "text",
          el,
          options: [],
          members: [],
        });
      }
      return out;
    },

    async fill(field, value) {
      if (field.kind === "radio" || field.kind === "checkbox") {
        return chooseRadio(field.members, value)
          ? { ok: true }
          : { ok: false, reason: `no choice reads "${value}"` };
      }
      if (hasValue(field.el)) return { ok: false, reason: "already filled" };
      if (field.kind === "combobox") return fillCombobox(field.el, [value]);
      return setControlValue(field.el, value)
        ? { ok: true }
        : { ok: false, reason: "the field rejected the value" };
    },

    /**
     * Every stored wording for one answer, against one open menu.
     *
     * Only the dropdowns need this. For anything else the ordinary one
     * attempt at a time loop is identical and simpler, so it is reused.
     */
    async fillAll(field, candidates) {
      if (field.kind !== "combobox") {
        for (const candidate of candidates) {
          const result = await this.fill(field, candidate);
          if (result.ok) return { ...result, value: result.value ?? candidate };
        }
        return { ok: false, reason: `no value fitted "${field.label}"` };
      }
      if (hasValue(field.el)) return { ok: false, reason: "already filled" };
      return fillCombobox(field.el, candidates);
    },
  });
})();
