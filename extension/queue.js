/**
 * queue.js — the apply queue panel.
 *
 * A thin view over the background worker. It holds no queue state of its own:
 * every button sends a message and every render comes from the worker's reply,
 * because the panel can be closed and reopened at any point in a run and a
 * second copy of the truth would drift from the first.
 *
 * It has no submit control, by design. A row can be marked submitted, which is
 * the applicant recording what they already did on the form, and that is the
 * only way a row reaches that state.
 */

"use strict";

const $ = (id) => document.getElementById(id);

// The state names, their labels and the display order are the worker's, not
// the panel's. A second copy here would drift the moment either side changed.
const { State, LABEL, HAS_TAB, sortRows, tally, clampConcurrency } = globalThis.JSQueue;

function send(message) {
  return chrome.runtime.sendMessage(message);
}

function notice(text) {
  const el = $("notice");
  el.textContent = text;
  el.hidden = !text;
}

function tallies(rows) {
  const by = tally(rows);
  const order = [
    State.NEEDS_ATTENTION,
    State.FILLED,
    State.SCANNING,
    State.OPENING,
    State.QUEUED,
    State.SUBMITTED,
    State.FAILED,
    State.SKIPPED,
  ];
  const el = $("tallies");
  el.replaceChildren();
  if (!rows.length) return;

  const total = document.createElement("span");
  total.className = "chip";
  total.textContent = `${rows.length} in the queue`;
  el.appendChild(total);

  for (const state of order) {
    if (!by[state]) continue;
    const chip = document.createElement("span");
    chip.className = `chip state s-${state}`;
    chip.textContent = `${by[state]} ${LABEL[state]}`;
    el.appendChild(chip);
  }
}

function render(queue) {
  const rows = queue.rows || [];
  tallies(rows);
  $("empty").hidden = rows.length > 0;
  $("conc").value = queue.concurrency || 5;
  $("start").disabled = queue.running || !rows.some((r) => r.state === State.QUEUED);
  $("pause").disabled = !queue.running;

  // Rows that want a human first, then the ones still working, then the rest.
  const sorted = sortRows(rows);

  const body = $("rows");
  body.replaceChildren();

  for (const row of sorted) {
    const tr = document.createElement("tr");
    tr.className = "row";

    // Posting
    const td1 = document.createElement("td");
    const co = document.createElement("div");
    co.className = "co";
    co.textContent = row.company || "(unknown company)";
    const ro = document.createElement("div");
    ro.className = "ro";
    ro.textContent = [row.title, row.location].filter(Boolean).join(" · ");
    const link = document.createElement("a");
    link.className = "note";
    link.href = row.url;
    link.target = "_blank";
    link.rel = "noreferrer";
    link.textContent = row.adapter ? `${row.adapter} form` : new URL(row.url).hostname;
    td1.append(co, ro, link);

    // State
    const td2 = document.createElement("td");
    const chip = document.createElement("span");
    chip.className = `state s-${row.state}`;
    chip.textContent = LABEL[row.state] || row.state;
    td2.appendChild(chip);

    // Field counts
    const td3 = document.createElement("td");
    td3.className = "counts";
    const touched = row.filled || row.needsYou || row.notFilled;
    td3.textContent = touched
      ? `${row.filled} in / ${row.needsYou} you / ${row.notFilled} no`
      : "—";

    // What needs the applicant
    const td4 = document.createElement("td");
    td4.className = "note";
    td4.textContent = row.note || "";

    // Actions
    const td5 = document.createElement("td");
    td5.className = "act";
    if (HAS_TAB.has(row.state) && row.tabId != null) {
      const focus = document.createElement("button");
      focus.textContent = "Open tab";
      focus.onclick = () => send({ type: "queue/focus", rowId: row.id });
      td5.appendChild(focus);
    }
    if (row.state !== State.SUBMITTED) {
      const done = document.createElement("button");
      done.textContent = "I submitted it";
      done.title = "Record that you pressed submit on the form yourself";
      done.onclick = () =>
        send({ type: "queue/mark", rowId: row.id, state: State.SUBMITTED });
      td5.appendChild(done);
    }
    if (row.state === State.QUEUED || row.state === State.NEEDS_ATTENTION) {
      const skip = document.createElement("button");
      skip.textContent = "Skip";
      skip.onclick = () => send({ type: "queue/mark", rowId: row.id, state: State.SKIPPED });
      td5.appendChild(skip);
    }

    tr.append(td1, td2, td3, td4, td5);
    body.appendChild(tr);
  }
}

async function refresh() {
  const res = await send({ type: "queue/state" });
  if (res?.queue) render(res.queue);
}

// ─────────────────────────────────────────────────────────────────── controls

$("load").onclick = async () => {
  notice("");
  const res = await send({ type: "queue/load", limit: 200 });
  if (!res.ok) {
    notice(
      `Could not read the tracker: ${res.error}. Start it with "job-sentinel serve", ` +
        "or paste posting URLs below instead.",
    );
    return;
  }
  if (res.count === 0) {
    notice(
      "The tracker has nothing waiting to be filled. Run a scan first, or paste URLs below.",
    );
  }
  await refresh();
};

$("add").onclick = async () => {
  const urls = $("urls")
    .value.split(/\s+/)
    .map((s) => s.trim())
    .filter((s) => /^https?:\/\//i.test(s));
  if (!urls.length) {
    notice("No usable URLs in that box. One per line, each starting with http.");
    return;
  }
  notice("");
  const res = await send({ type: "queue/add", postings: urls });
  $("urls").value = "";
  if (res.ok && res.added === 0) notice("Every one of those is already in the queue.");
  await refresh();
};

$("start").onclick = async () => {
  await send({ type: "queue/start", concurrency: clampConcurrency($("conc").value) });
  await refresh();
};

$("pause").onclick = async () => {
  await send({ type: "queue/pause" });
  await refresh();
};

$("clear").onclick = async () => {
  await send({ type: "queue/clear" });
  notice("");
  await refresh();
};

// The worker pushes after every change, so the table follows a run live.
chrome.runtime.onMessage.addListener((msg) => {
  if (msg?.type === "queue/changed" && msg.queue) render(msg.queue);
});

refresh();
