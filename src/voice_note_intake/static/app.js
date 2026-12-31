// The capture app: one page with four screens (capture, history, a note's timeline,
// a proposal). The address decides which one is shown, so links and Back work.
import {
  addCapture, allCaptures, deleteCapture, displayStatus, exportCapture, fetchSent, forgetRecording, isDeleted, keepPiece, keepRecording,
  keptRecordings, openOutbox, pump, retryCapture, startPart,
} from "./outbox.js";
import {
  approvedText, canDecide, captureText, entryGroup, entryState, entryTitle, entryUrl, fetchProposal, fetchProposals,
  historyEntries, kindName, layoutText, matches, noteLink, noteName, resultName, sessionLink, splitQuestions, urlFor,
} from "./proposals.js";
import {
  clock, composer, dayOf, drawWave, el, icon, isPlaying, isRecording, joinRecordings, keepAwake, player, record, releasePlayers,
  showMessage, shrink, stopRecording, timeOf, toast, when,
} from "./ui.js";

const PUMP_MS = 1500;
const HISTORY_MS = 30_000;
const HISTORY_WATCHED_MS = 5_000;
const $ = selector => document.querySelector(selector);

const state = {
  captures: [], // on this device
  sent: [], // on the server, from any device
  proposals: [],
  serverError: false,
  search: "", // what is searched for in the history
  found: [], // the captures the server found for it
  deleteNotes: false, // whether a note can be deleted along with its capture
  retentionDays: 30,
  sessionSchemes: [],
  webPush: false,
  runners: {},
  latest: null, // the capture sent last, followed on the capture screen
  decided: null, // the entry just decided on, which offers the next proposal
};
const runnerLabel = name => state.runners[name]?.label || name || "The runner";
// This device's own copy of a capture wins: it has the recording.
function knownCaptures() {
  const here = new Set(state.captures.map(capture => capture.requestId));
  return [...state.captures, ...state.sent.filter(capture => !here.has(capture.requestId))];
}
const entries = (captures = knownCaptures()) =>
  historyEntries(captures, state.proposals).filter(entry => !isDeleted(entry.id));

// ---- Addresses

function currentScreen() {
  const { pathname, search } = window.location;
  const params = new URLSearchParams(search);
  const proposal = pathname.match(/^\/proposals\/([^/]+)$/);
  if (proposal) return { name: "proposal", id: decodeURIComponent(proposal[1]) };
  if (pathname === "/history" || pathname === "/proposals") return { name: "history" };
  if (params.has("capture")) return { name: "note", id: params.get("capture") };
  if (params.has("note")) return { name: "note", id: `note:${params.get("note")}` };
  return { name: "capture" };
}
const address = () => window.location.pathname + window.location.search;

function navigate(url, { replace = false } = {}) {
  // Going back to where this page was opened from is a real step back.
  if (replace && window.history.state?.from === url) return window.history.back();
  if (replace) window.history.replaceState({ from: window.history.state?.from }, "", url);
  else window.history.pushState({ from: address() }, "", url);
  showScreen();
}

let shown = null;
const scrolled = new Map(); // where the history list and each note were left
// The history screen last open: History returns to it from Capture, also after the app was closed.
let historyPlace = window.localStorage.getItem("history-place") || "/history";
function keepHistoryPlace(url) {
  historyPlace = url;
  window.localStorage.setItem("history-place", url);
}
const scroller = key => (key.startsWith("history:") ? $("#history-scroll") : key.startsWith("note:") ? $("#note-steps") : null);
function showScreen({ focus = true } = {}) {
  const screen = currentScreen();
  const key = `${screen.name}:${screen.id || ""}`;
  if (shown === key) return;
  if (shown) {
    const list = scroller(shown);
    if (list) scrolled.set(shown, list.scrollTop);
    if (isRecording()) stopRecording();
    releasePlayers($("#note-steps"));
    closeDelete();
  }
  if (screen.name !== "note") state.decided = null;
  // This page has now been visited, however it was reached.
  window.PushTarget?.clear(window.location.href).catch(() => {});
  shown = key;
  for (const name of ["capture", "history", "note", "proposal"]) $(`#view-${name}`).hidden = name !== screen.name;
  $("#tabs").hidden = false;
  const tab = screen.name === "capture" ? "capture" : "history";
  for (const link of document.querySelectorAll("[data-nav]")) {
    if (link.dataset.nav === tab) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (tab === "history") keepHistoryPlace(address());
  // On a history screen, History leads back to the list.
  $("[data-nav=history]").setAttribute("href", tab === "history" ? "/history" : historyPlace);
  drawn.clear();
  if (screen.name === "proposal") openProposal(screen.id);
  if (screen.name === "history") tabFromAddress();
  draw();
  if (screen.name === "history" || scrolled.has(key)) {
    const list = scroller(key);
    if (list) list.scrollTop = scrolled.get(key) || 0;
  }
  if (screen.name !== "capture") refreshHistory();
  document.title = { capture: "Capture", history: "History", note: "Note", proposal: "Proposal" }[screen.name];
  if (focus) $(`#view-${screen.name} h1`)?.focus({ preventScroll: true });
}

document.addEventListener("click", event => {
  const link = event.target.closest("a[href^='/']");
  if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || link.target) return;
  event.preventDefault();
  navigate(link.getAttribute("href"), { replace: link.dataset.back !== undefined });
});

// ---- Drawing. Each part is redrawn only when what it shows has changed.

const drawn = new Map();
function changed(part, value) {
  const text = JSON.stringify(value);
  if (drawn.get(part) === text) return false;
  drawn.set(part, text);
  return true;
}

function draw() {
  const screen = currentScreen();
  const all = entries();
  const needs = all.filter(entry => entryGroup(entry) === "you").length;
  const count = $("#needs-count");
  count.hidden = !needs;
  count.textContent = String(needs);
  count.setAttribute("aria-label", `${needs} need you`);
  if (screen.name === "capture") drawLatest(all);
  if (screen.name === "history") drawHistory(all, needs);
  if (screen.name === "note") drawNote(all, screen.id);
}

// ---- Capture

const panels = () => [...document.querySelectorAll("[data-panel]")];
const activePanel = () => panels().find(panel => !panel.hidden);
let voice = null;

function showPanel(name) {
  for (const panel of panels()) panel.hidden = panel.dataset.panel !== name;
  showMessage("#capture-message", "");
  if (name === "type") $("#capture-text").focus();
}

function drawSlab(mode) {
  const slab = $("#record-slab");
  slab.hidden = mode === "review";
  $("#record-review").hidden = mode !== "review";
  $("#record-others").hidden = mode !== "ready";
  $("#record-wave").hidden = mode !== "recording";
  $("#tabs").hidden = mode === "recording";
  if (mode !== "recording") $("#stay-awake").hidden = true;
  $("#latest-capture").classList.toggle("covered", mode !== "ready");
  slab.setAttribute("aria-label", mode === "recording" ? "Stop recording" : "Start recording");
  $("#record-title").classList.toggle("digits", mode === "recording");
  if (mode === "recording") {
    $("#record-title").textContent = "0:00";
    $("#record-hint").textContent = "Tap to stop";
  } else {
    $("#record-title").replaceChildren("Tap", document.createElement("br"), "to talk");
    $("#record-hint").replaceChildren(icon("mic"));
  }
}

function reviewRecording(result) {
  voice = { ...result, levels: shrink(result.bars) };
  releasePlayers($("#recording-preview"));
  $("#recording-preview").replaceChildren(
    el("p", { class: "slab-title digits" }, clock(voice.seconds)),
    player({ ...voice, label: "recording" }),
  );
  drawSlab("review");
}

// One recording from the part before and the part after an interruption. When the
// browser cannot join them, the first goes ahead as a note of its own in the same thread.
async function joinParts(earlier, later) {
  let result;
  try {
    result = { ...await joinRecordings(earlier, later), threadId: earlier.threadId };
  } catch (_error) {
    const chosen = $("#record-thread-choice").value;
    const threadId = earlier.threadId || (chosen === "new" ? crypto.randomUUID() : chosen);
    const { blob, seconds, bars } = earlier;
    state.latest = await addCapture({ form: "voice", audioBlob: blob, seconds, levels: shrink(bars), previewText: "Voice note", threadId });
    result = { ...later, threadId, apart: true };
  }
  await keepRecording(result);
  return result;
}
const APART = "The two parts could not be joined, so the first was sent as its own note. This is the rest.";

// With an earlier recording, what is said now is added to its end.
async function startRecording(earlier = null) {
  showMessage("#capture-message", "");
  for (const audio of $("#recording-preview").querySelectorAll("audio")) audio.pause();
  const part = earlier ? 1 : 0;
  const slab = $("#record-slab");
  try {
    let result = await record({
      onStart: () => {
        startPart(part);
        drawSlab("recording");
        $("#record-title").textContent = clock(earlier?.seconds || 0);
      },
      onPiece: piece => keepPiece(part, piece),
      onAwake: held => { $("#stay-awake").hidden = held; },
      onTick: (seconds, levels) => {
        $("#record-title").textContent = clock((earlier?.seconds || 0) + seconds);
        drawWave($("#record-wave"), levels.slice(-40));
      },
    });
    if (!result.blob.size) throw new Error(earlier ? "Nothing more was recorded." : "Nothing was recorded. Try again.");
    const { cutOff } = result;
    if (earlier) {
      slab.disabled = true;
      $("#record-hint").textContent = "Joining";
      result = await joinParts(earlier, result);
    }
    reviewRecording(result);
    if (result.apart) showMessage("#capture-message", APART);
    else if (cutOff) showMessage("#capture-message", `The recording was cut off at ${clock(result.seconds)}. Everything before that is here. Continue, or send it.`);
    $("#send-recording").focus();
  } catch (error) {
    drawSlab(earlier ? "review" : "ready");
    showMessage("#capture-message", error.message, true);
  } finally {
    slab.disabled = false;
  }
}

function discardRecording() {
  releasePlayers($("#recording-preview"));
  $("#recording-preview").replaceChildren();
  voice = null;
  forgetRecording();
  showMessage("#capture-message", "");
  drawSlab("ready");
}

async function store(capture, button) {
  const thread = activePanel().querySelector("[data-thread-choice]");
  button.disabled = true;
  try {
    state.latest = await addCapture({ ...capture, threadId: thread.value === "new" ? capture.threadId : thread.value });
  } catch (_error) {
    button.disabled = false;
    showMessage("#capture-message", "Could not save this on the device. Please try again.", true);
    return false;
  }
  button.disabled = false;
  thread.value = "new";
  showPanel("record");
  refresh();
  return true;
}

async function sendTyped() {
  const field = $("#capture-text");
  const text = field.value;
  if (!text.trim() || !await store({ form: "typed", text, previewText: text }, $("#send-capture"))) return;
  field.value = "";
  readyButtons();
}

async function sendVoice() {
  if (!voice) return;
  const { blob, seconds, levels, threadId } = voice;
  if (await store({ form: "voice", audioBlob: blob, seconds, levels, threadId, previewText: "Voice note" }, $("#send-recording"))) discardRecording();
}

let forwardComment;
async function sendForward() {
  const field = $("#forwarded-text");
  const forwardedText = field.value;
  if (!forwardedText.trim() || isRecording()) return;
  const spoken = forwardComment.recording();
  const comment = spoken ? null : forwardComment.text().trim() ? forwardComment.text() : null;
  const stored = await store({
    form: "forwarded",
    forwardedText,
    comment,
    commentAudioBlob: spoken?.blob || null,
    seconds: spoken?.seconds,
    levels: spoken?.levels,
    previewText: comment || forwardedText,
  }, $("#send-forward"));
  if (!stored) return;
  field.value = "";
  forwardComment.clear();
  readyButtons();
}

function readyButtons() {
  $("#send-capture").disabled = !$("#capture-text").value.trim();
  $("#send-forward").disabled = !$("#forwarded-text").value.trim() || isRecording();
}

async function readClipboard() {
  try {
    if (!navigator.clipboard?.readText) throw new Error("Clipboard access unavailable");
    const text = await navigator.clipboard.readText();
    if (!text) return showMessage("#capture-message", "The clipboard is empty.");
    $("#forwarded-text").value = text;
    showMessage("#capture-message", "");
    readyButtons();
  } catch (_error) {
    showMessage("#capture-message", "Could not read the clipboard. Paste the text here instead.", true);
  }
}

function drawLatest(all) {
  const entry = all.find(item => item.capture?.requestId === state.latest) ||
    all.find(item => item.capture && !item.capture.elsewhere && !["completed", "failed"].includes(item.capture.status));
  const line = $("#latest-capture");
  const value = entry && [entry.id, entryState(entry, runnerLabel)[0], entryTitle(entry)];
  if (!changed("latest", value || null)) return;
  line.hidden = !entry;
  if (!entry) return;
  line.href = entryUrl(entry);
  line.textContent = `${value[1]}: ${value[2]}`;
}

let threadsReadAt = 0;
async function refreshThreads() {
  if (Date.now() - threadsReadAt < 10_000) return;
  threadsReadAt = Date.now();
  try {
    const response = await fetch("/v1/threads?limit=20", { cache: "no-store" });
    if (!response.ok) return;
    const { threads } = await response.json();
    for (const select of document.querySelectorAll("[data-thread-choice]")) {
      const selected = select.value;
      select.replaceChildren(new Option("New thread", "new"), ...(threads || []).map(thread => {
        const preview = (thread.preview || "").replace(/\s+/g, " ").slice(0, 46);
        return new Option(preview || thread.thread_id.slice(0, 8), thread.thread_id);
      }));
      if ([...select.options].some(option => option.value === selected)) select.value = selected;
    }
  } catch (_error) {
    // Choosing a thread is optional while offline; a new thread remains available.
  }
}

// ---- History

const TABS = ["you", "work", "done", "all"];
// The tab last chosen, kept until the app is closed: opening a notification reloads the page.
let tab = window.sessionStorage.getItem("history-tab");
function chooseTab(name) {
  tab = name;
  window.sessionStorage.setItem("history-tab", name);
}
function tabFromAddress() {
  const wanted = window.location.hash.slice(1);
  if (TABS.includes(wanted)) chooseTab(wanted);
}

function drawHistory(all, needs) {
  const groups = Object.fromEntries(TABS.map(name => [name, name === "all" ? all : all.filter(entry => entryGroup(entry) === name)]));
  // Without a choice, open on the first tab that has something.
  const active = tab || TABS.find(name => groups[name].length) || "all";
  const searching = Boolean(state.search);
  const list = searching ? searchResults() : groups[active];
  const rows = list.map(entry => {
    const [text, kind] = entryState(entry, runnerLabel);
    const day = dayOf(entry.at);
    return { url: entryUrl(entry), title: (searching && foundText(entry)) || entryTitle(entry), text, kind, at: entry.at, time: day === "Today" ? timeOf(entry.at) : day, group: entryGroup(entry) };
  });
  if (!changed("history", [active, needs, groups.work.length, rows, state.search, state.serverError])) return;
  $("#history-heading").textContent = needs ? `${needs} need${needs === 1 ? "s" : ""} you` : all.length ? "All clear" : "History";
  $("#working-count").textContent = groups.work.length ? ` ${groups.work.length}` : "";
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.setAttribute("aria-pressed", String(button.dataset.tab === active));
  }
  showMessage("#history-message", state.serverError ? "Could not reach the server, so this may be out of date." : "", state.serverError);
  const empty = $("#history-empty");
  empty.hidden = rows.length > 0;
  empty.textContent = searching ? `Nothing found for “${state.search}”.` : all.length ? "Nothing here." : "What you capture will appear here.";
  $("#history-tabs").hidden = searching;
  $("#clear-search").hidden = !searching;
  $("#history-list").replaceChildren(...rows.map(row => el("li", {},
    el("a", { class: `row ${row.group}`, href: row.url },
      el("span", { class: "row-text" }, el("b", {}, row.title.slice(0, 220)), el("small", { class: row.kind }, row.text)),
      el("time", { datetime: row.at }, row.time)))));
}

// Searching looks through every note, whichever tab was open.

function searchResults() {
  const here = knownCaptures();
  const listed = new Set(here.map(capture => capture.requestId));
  const found = new Set(state.found.map(capture => capture.requestId));
  const words = state.search.toLowerCase().split(/\s+/);
  return entries([...here, ...state.found.filter(capture => !listed.has(capture.requestId))])
    .filter(entry => found.has(entry.id) || matches(entry, words));
}
const foundText = entry => state.found.find(capture => capture.requestId === entry.id)?.previewText;

let searchTimer;
function search(text) {
  const wanted = text.trim();
  if (wanted === state.search) return;
  state.search = wanted;
  state.found = [];
  $("#history-scroll").scrollTop = 0;
  draw();
  clearTimeout(searchTimer);
  if (wanted) searchTimer = setTimeout(searchServer, 250);
}

async function searchServer() {
  const wanted = state.search;
  try {
    const found = await fetchSent(state.retentionDays, wanted);
    if (state.search !== wanted) return;
    state.found = found;
    state.serverError = false;
  } catch (_error) {
    if (state.search !== wanted) return;
    state.serverError = true;
  }
  draw();
}

// ---- A note's timeline

const jobs = new Map(); // captures this device does not hold; false when the server has none
const readingJobs = new Set();
const comments = new Map(); // proposal ID -> { stamp, list }

function readMissing(entry, id) {
  const job = jobs.get(id);
  const missing = entry?.capture?.elsewhere
    ? job !== false && !(job?.updated_at >= entry.capture.updatedAt)
    : !entry?.capture && !id.startsWith("note:") && !job && job !== false;
  if (missing && !readingJobs.has(id)) {
    readingJobs.add(id);
    fetch(`/v1/jobs/${encodeURIComponent(id)}`, { cache: "no-store" }).then(async response => {
      if (!response.ok && response.status !== 404) return;
      jobs.set(id, response.ok && await response.json());
      draw();
    }).catch(() => {}).finally(() => readingJobs.delete(id)); // the next tick tries again
  }
  for (const proposal of entry?.proposals || []) {
    if (proposal.status === "pending" || comments.get(proposal.proposal_id)?.stamp === proposal.updated_at) continue;
    comments.set(proposal.proposal_id, { stamp: proposal.updated_at, list: comments.get(proposal.proposal_id)?.list || [] });
    fetchProposal(proposal.proposal_id).then(detail => {
      comments.get(proposal.proposal_id).list = detail.comments;
      state.runners = detail.runners || state.runners;
      draw();
    }, () => comments.delete(proposal.proposal_id));
  }
}

function captureFromJob(job) {
  return {
    requestId: job.request_id, form: job.form, text: job.text, forwardedText: job.forwarded_text, comment: job.comment,
    transcript: job.transcript, notePath: job.note_path, noteSaved: Boolean(job.note_path), status: job.status,
    createdAt: job.created_at, received: true, elsewhere: true,
  };
}

function step(name, title, { at, tone, body = [] } = {}) {
  return el("li", { class: `step ${tone || ""}` }, el("span", { class: "dot" }, icon(name)), el("div", {},
    el("p", { class: "step-title" }, el("b", {}, title), at && el("time", { datetime: at }, timeOf(at))), ...body));
}
const quiet = text => el("p", { class: "quiet" }, text);

function captureSteps(capture) {
  const verb = { voice: "You said", typed: "You wrote", forwarded: "You forwarded" }[capture.form] || "You captured";
  const body = [];
  const text = captureText(capture);
  if (capture.form === "forwarded") {
    body.push(el("p", { class: "quoted" }, capture.forwardedText));
    if (capture.comment || capture.transcript) body.push(el("p", {}, capture.comment || capture.transcript));
  } else if (capture.form !== "voice" || capture.transcript) {
    body.push(el("p", {}, text));
  }
  for (const [field, label] of [["audioBlob", "voice note"], ["commentAudioBlob", "spoken comment"]]) {
    if (capture[field]) body.push(player({ blob: capture[field], seconds: capture.seconds, levels: capture.levels, label }));
  }
  if (!capture.elsewhere) {
    const actions = el("div", { class: "text-actions" }, el("button", {
      type: "button", onclick: () => exportCapture(capture),
    }, "Export"));
    if (capture.commentAudioBlob) {
      actions.append(el("button", { type: "button", onclick: () => exportCapture(capture, "commentAudioBlob") }, "Export spoken comment"));
    }
    body.push(actions);
  }
  const steps = [step({ voice: "mic", typed: "keys", forwarded: "clip" }[capture.form] || "note", verb, { at: capture.createdAt, body })];
  if (capture.status === "completed") {
    steps.push(step("note", "Note written", { body: capture.notePath ? [quiet(noteName(capture.notePath))] : [] }));
  } else if (capture.status === "failed") {
    const problem = el("p", { class: "message", role: "status" });
    const retry = el("button", { class: "key primary", type: "button" }, "Retry");
    retry.addEventListener("click", async () => {
      retry.disabled = true;
      try {
        await retryCapture(capture);
        if (capture.elsewhere) refreshHistory();
        else refresh();
      } catch (_error) {
        showMessage(problem, "Could not retry. Check your connection and try again.", true);
        retry.disabled = false;
      }
    });
    steps.push(step("note", displayStatus(capture), { tone: "failed", body: [
      quiet(capture.noteSaved
        ? "Your note is in the vault, but a later step failed. Retry finishes it and keeps any edits."
        : "The server still has this capture. Retry processes it again."),
      retry, problem,
    ] }));
  } else {
    steps.push(step("note", displayStatus(capture), { tone: "busy", body: capture.sendError
      ? [quiet("Saved on this device. It will send when the intake is reachable and this app is open.")] : [] }));
  }
  return steps;
}

function proposalSteps(proposal, named) {
  const said = (comments.get(proposal.proposal_id)?.list || []).map(comment =>
    quiet(`You ${comment.comment_type === "spoken" ? "said" : "wrote"}: “${comment.text}”`));
  const url = `/proposals/${encodeURIComponent(proposal.proposal_id)}`;
  const open = proposal.status === "pending";
  const steps = [step("chat", "Proposal", { at: proposal.created_at, body: [
    named && el("p", {}, proposal.reason),
    open || proposal.status === "expired"
      ? el("a", { class: `key ${open ? "primary" : ""}`, href: url }, "Review proposal")
      : el("div", { class: "text-actions" }, el("a", { href: url }, "View proposal")),
  ] })];
  const run = proposal.runner_session_ref && sessionLink(proposal.runner_session_ref, state.sessionSchemes);
  switch (proposal.status) {
    case "revised": steps.push(step("chat", "You asked for changes", { body: said })); break;
    case "skipped": steps.push(step("close", "You skipped it", { body: said })); break;
    case "expired": steps.push(step("clock", "Expired without an answer")); break;
    case "approved": steps.push(step("check", approvedText(proposal), { body: said })); break;
    case "running":
    case "done":
    case "failed":
      if (proposal.kind !== "reminder") steps.push(step("check", "You approved it", { at: proposal.approved_at, body: said }));
      if (proposal.status === "running") {
        steps.push(step("run", `${runnerLabel(proposal.runner)} is working on it`, { tone: "busy", body: run
          ? [el("div", { class: "text-actions" }, el("a", { href: run, target: "_blank", rel: "noopener noreferrer" }, "Open run"))] : [] }));
      } else if (proposal.status === "done") {
        steps.push(step(proposal.kind === "reminder" ? "clock" : "note", resultName(proposal.kind), { at: proposal.completed_at, body: proposal.result_note_path
          ? [quiet(noteName(proposal.result_note_path)), el("a", { class: "key", href: noteLink(proposal.result_note_path) }, "Open note")]
          : said }));
      } else {
        steps.push(step("run", "The run failed", { tone: "failed", body: [
          proposal.run_error && quiet(proposal.run_error), el("a", { class: "key primary", href: url }, "Review run")] }));
      }
  }
  return steps;
}

function drawNote(all, id) {
  let entry = all.find(item => item.id === id);
  readMissing(entry, id);
  const job = jobs.get(id);
  const unread = job === undefined && !id.startsWith("note:");
  if (job && (!entry?.capture || entry.capture.elsewhere)) {
    entry = { ...entry, id, at: job.created_at, capture: captureFromJob(job), proposals: entry?.proposals || [] };
  } else if (entry?.capture?.elsewhere) {
    entry = null; // only listed so far
  }
  const waiting = state.decided === id
    ? all.find(item => item.id !== id && item.proposals.some(proposal => proposal.status === "pending")) : null;
  const next = waiting?.proposals.find(proposal => proposal.status === "pending");
  const value = [entry, entry?.proposals.map(proposal => comments.get(proposal.proposal_id)?.list), next?.proposal_id, state.runners, unread];
  // Rebuilding replaces the audio players, so let a playing recording finish first.
  if (isPlaying($("#note-steps")) || !changed("note", value)) return;
  const steps = $("#note-steps");
  // The newest step is the one that matters, so follow it unless the owner scrolled up.
  const atEnd = steps.dataset.note !== id || steps.scrollHeight - steps.scrollTop - steps.clientHeight < 40;
  releasePlayers(steps);
  $("#next-proposal").hidden = !next;
  drawDelete(entry);
  if (next) $("#next-proposal").href = `/proposals/${encodeURIComponent(next.proposal_id)}`;
  if (!entry) {
    // Don't bring the owner back to a note that is gone.
    if (!unread) keepHistoryPlace("/history");
    $("#note-heading").textContent = "Note";
    $("#note-steps").replaceChildren(el("li", {}, quiet(unread ? "Loading…" : "This note could not be found.")));
    return;
  }
  $("#note-heading").textContent = dayOf(entry.at);
  const named = entry.proposals.length > 1 || !entry.capture;
  $("#note-steps").replaceChildren(
    ...(entry.capture ? captureSteps(entry.capture)
      : [step("note", entry.notePath ? "From your vault" : "Your note", { body: entry.notePath ? [quiet(entry.notePath)] : [] })]),
    ...entry.proposals.flatMap(proposal => proposalSteps(proposal, named)),
  );
  steps.dataset.note = id;
  if (atEnd) steps.scrollTop = steps.scrollHeight;
}

// Deleting asks first, in place of the tabs.

function closeDelete() {
  $("#note-delete").hidden = true;
  $("#note-delete").replaceChildren();
  $("#tabs").hidden = false;
}

function drawDelete(entry) {
  const button = $("#delete-capture");
  const capture = entry?.capture;
  // Something being worked on can be deleted once it is finished.
  button.hidden = !capture || (capture.received && !["completed", "failed"].includes(capture.status)) ||
    entry.proposals.some(proposal => proposal.status === "running");
  if (button.hidden && !$("#note-delete").hidden && !$("#note-delete").querySelector(":disabled")) closeDelete();
  button.onclick = () => askDelete(entry);
}

function askDelete(entry) {
  const { capture } = entry;
  const problem = el("p", { class: "message error", role: "alert" });
  const note = capture.notePath && state.deleteNotes ? el("input", { type: "checkbox" }) : null;
  const cancel = el("button", { class: "key", type: "button", onclick: () => { closeDelete(); $("#delete-capture").focus(); } }, "Cancel");
  const confirm = el("button", { class: "key primary", type: "button" }, "Delete");
  const what = [capture.form === "voice" && "its recording", "its text", entry.proposals.length && "its proposals"].filter(Boolean);
  confirm.addEventListener("click", async () => {
    const controls = [cancel, confirm, note].filter(Boolean);
    controls.forEach(item => { item.disabled = true; });
    confirm.textContent = "Deleting…";
    problem.textContent = "";
    let noteDeleted;
    try {
      noteDeleted = await deleteCapture(capture, Boolean(note?.checked));
    } catch (error) {
      problem.textContent = error instanceof TypeError ? "Could not reach the server. Check your connection and try again." : error.message;
      confirm.textContent = "Delete";
      controls.forEach(item => { item.disabled = false; });
      return;
    }
    toast(note?.checked && !noteDeleted ? "Deleted. Its note was not in the vault any more." : "Deleted.");
    state.captures = await allCaptures();
    if (currentScreen().id === entry.id) navigate("/history", { replace: true });
    else draw();
  });
  $("#note-delete").replaceChildren(el("div", { class: "change", role: "group", "aria-labelledby": "delete-title" },
    el("h2", { id: "delete-title", tabindex: -1 }, "Delete this capture?"),
    quiet(`This removes ${new Intl.ListFormat("en", { type: "conjunction" }).format(what)} for good.${
      capture.notePath && !note ? " The note stays in your vault." : ""}`),
    note && el("label", { class: "check" }, note, "Also delete the note from my vault"),
    problem, el("div", { class: "keys split" }, cancel, confirm)));
  $("#tabs").hidden = true;
  $("#note-delete").hidden = false;
  $("#delete-title").focus({ preventScroll: true });
}

// ---- A proposal

const replies = new Map(); // proposal ID -> its comment box, kept while the app is open
let openedProposal = null;

let openedStamp = null;
let deciding = false;

async function openProposal(id, { again = false } = {}) {
  const view = $("#view-proposal");
  openedProposal = id;
  if (!again) view.replaceChildren(el("p", { class: "message pad", role: "status" }, "Loading…"));
  try {
    const proposal = await fetchProposal(id);
    if (openedProposal !== id || currentScreen().name !== "proposal") return;
    state.runners = proposal.runners || {};
    openedStamp = proposal.updated_at;
    drawProposal(proposal);
    if (!again) view.querySelector("h1").focus({ preventScroll: true });
  } catch (error) {
    if (openedProposal !== id || again) return;
    // fetch() rejects with a TypeError when the server cannot be reached.
    const offline = error instanceof TypeError;
    if (!offline) keepHistoryPlace("/history");
    const text = offline ? "Could not reach the server. Check your connection and try again." : error.message;
    view.replaceChildren(
      el("div", { class: "bar back pad" }, el("a", { class: "icon-button", href: "/history", "data-back": true, "aria-label": "Back to history" }, icon("back"))),
      el("p", { class: "message error pad", role: "alert" }, text));
  }
}

// The open proposal changed elsewhere, such as its run finishing.
function followProposal() {
  if (deciding || currentScreen().name !== "proposal" || replies.get(openedProposal)?.hasContent()) return;
  const latest = state.proposals.find(proposal => proposal.proposal_id === openedProposal);
  if (latest && openedStamp && latest.updated_at !== openedStamp) openProposal(openedProposal, { again: true });
}

function sessionRow(label, reference) {
  if (!reference) return [];
  const href = sessionLink(reference, state.sessionSchemes);
  const text = el("code", { hidden: true }, reference);
  const copy = el("button", { type: "button" }, href ? "Copy link" : `Copy ${label} reference`);
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(reference);
      copy.textContent = "Copied";
    } catch (_error) {
      copy.textContent = "Copy failed";
      text.hidden = false;
    }
  });
  if (!navigator.clipboard) {
    copy.hidden = true;
    text.hidden = Boolean(href);
  }
  return [href && el("a", { href, target: "_blank", rel: "noopener noreferrer" }, `Open ${label}`), copy, text];
}

function localDateTime(value) {
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

// The runner to use and, for each list it offers, a choice: the last one used,
// then the runner's default, then the first.
function runnerPicker(proposal, available, onChange) {
  const element = el("div", { class: "runner" });
  let name = available[0][0];
  const choice = (label, options, remembered, fallback) => {
    const select = el("select", {}, ...options.map(option => new Option(option, option)));
    select.value = [remembered, fallback].find(value => options.includes(value)) ?? options[0];
    return [el("label", {}, el("span", {}, label), select), select];
  };
  const picked = {};
  function drawChoices() {
    const runner = Object.fromEntries(available)[name];
    const last = proposal.last_runner_options?.[name];
    const parts = [];
    for (const [key, label, options, fallback] of [
      ["model", "Model", runner.models || [], runner.default_model],
      ["effort", "Effort", runner.efforts || [], runner.default_effort],
    ]) {
      delete picked[key];
      if (!options.length) continue;
      const [part, select] = choice(label, options, last?.[key], fallback);
      picked[key] = select;
      parts.push(part);
    }
    choices.replaceChildren(...parts);
    onChange(runner.label || name);
  }
  const choices = el("div", { class: "choices" });
  if (available.length > 1) {
    const select = el("select", {}, ...available.map(([key, runner]) => new Option(runner.label || key, key)));
    select.addEventListener("change", () => { name = select.value; drawChoices(); });
    element.append(el("label", {}, el("span", {}, "Run with"), select));
  }
  element.append(choices);
  return {
    element,
    start: drawChoices,
    addTo(body) {
      body.set("runner", name);
      for (const [key, select] of Object.entries(picked)) body.set(key, select.value);
    },
  };
}

function drawProposal(proposal) {
  const view = $("#view-proposal");
  const id = proposal.proposal_id;
  const back = urlFor(proposal);
  const reminder = proposal.kind === "reminder";
  const active = canDecide(proposal);
  const retry = proposal.status === "failed";
  const { text, questions } = splitQuestions(proposal.content);
  const asking = active && questions.length > 0;
  if (!replies.has(id)) replies.set(id, composer({ label: "Add a comment" }));
  const reply = replies.get(id);
  const replyLabel = asking ? "Your answer" : "Add a comment";
  reply.setLabel(replyLabel);

  const note = [kindName(proposal.kind)];
  if (proposal.status !== "pending") note.push(proposal.status);
  if (asking) note.push(`${questions.length} question${questions.length === 1 ? "" : "s"} at the end`);
  const list = (tag, items) => el(tag, {}, ...items.map(item => el("li", {}, item)));
  const article = el("article", {},
    el("h1", { tabindex: "-1" }, proposal.reason),
    el("p", { class: "source" }, sourceText(proposal)),
    el("div", { class: "prose" }, ...layoutText(text).map(block =>
      block.type === "text" ? el("p", {}, block.text) : list(block.type === "numbers" ? "ol" : "ul", block.items))));
  if (!active && questions.length) article.append(el("div", { class: "prose" }, el("p", {}, "Questions for you:"), list("ul", questions)));
  if (proposal.run_error) article.append(el("p", { class: "message error" }, proposal.run_error));
  if (!active && reminder) {
    article.append(quiet(proposal.status === "done" ? `Reminder sent ${when(proposal.completed_at)}`
      : `Reminder ${proposal.status === "approved" ? "set" : "proposed"} for ${when(proposal.proposed_at)}`));
  }
  for (const comment of proposal.comments) {
    article.append(el("p", { class: "quoted" }, `You ${comment.comment_type === "spoken" ? "said" : "wrote"}: “${comment.text}”`));
  }

  const links = el("div", { class: "text-actions links" });
  if (proposal.result_note_path) links.append(el("a", { href: noteLink(proposal.result_note_path) }, "Open result note"));
  links.append(...[...sessionRow("run", proposal.runner_session_ref), ...sessionRow("proposer session", proposal.proposer_session_ref)].filter(Boolean));

  const page = el("div", { class: "scroll" }, el("main", { class: "reading" },
    el("div", { class: "bar back" },
      el("a", { class: "icon-button", href: back, "data-back": true, "aria-label": "Back to this note" }, icon("back")),
      el("p", { class: "quiet" }, note.join(", "))),
    article));
  const reading = page.firstChild;
  $("#tabs").hidden = active;
  if (!active) {
    reading.append(links);
    view.replaceChildren(page);
    if (proposal.status === "skipped") view.append(reopenDock(id));
    return;
  }

  // Deciding: the answer and options follow the text; the buttons stay in reach.
  const runners = Object.entries(proposal.runners || {});
  const available = runners.filter(([, runner]) => runner.available === true);
  const runnable = !reminder;
  // With no runner plug-in there is nothing to run: approving only records the decision.
  const recordOnly = runnable && !runners.length && !retry;
  const problem = el("p", { class: "message error", role: "alert" });
  const approve = el("button", { class: "key primary", type: "button" }, reminder ? "Set reminder" : retry ? "Retry" : "Approve");
  const skip = el("button", { class: "key", type: "button" }, "Skip");
  const revise = el("button", { class: "key", type: "button" }, "Revise");
  const pending = proposal.status === "pending";
  let picker = null;
  let due = null;

  const answer = el("section", { class: "answer", "aria-label": "Your decision" });
  if (asking) answer.append(el("h2", {}, questions.length === 1 ? "One question for you" : `${questions.length} questions for you`), list("ul", questions));
  const replyHome = el("div", {}, reply.element);
  answer.append(replyHome);
  if (reminder) {
    due = el("input", { type: "datetime-local", required: proposal.status === "expired" });
    // An expired reminder needs a new time.
    if (proposal.proposed_at && proposal.status !== "expired") due.value = localDateTime(proposal.proposed_at);
    answer.append(el("label", {}, el("span", {}, "Remind me"), due));
  } else if (available.length) {
    picker = runnerPicker(proposal, available, label => {
      if (available.length > 1) approve.textContent = `${retry ? "Retry" : "Approve"} with ${label}`;
    });
    answer.append(picker.element);
  } else {
    answer.append(quiet(recordOnly
      ? "No runner plug-in is configured, so approving only records your decision."
      : "No runner is currently available."));
    approve.disabled = !recordOnly;
  }
  reading.append(answer, links);

  const buttons = el("div", { class: "keys decide" }, ...(pending || retry ? [skip] : []), ...(pending ? [revise] : []), approve);
  // Skip and Revise open the same panel first, so a comment can go with either.
  const changeTitle = el("h2", { id: "change-title" });
  const changeHome = el("div", {});
  const cancel = el("button", { class: "key", type: "button" }, "Cancel");
  const send = el("button", { class: "key primary", type: "button" });
  const change = el("div", { class: "change", role: "group", "aria-labelledby": "change-title", hidden: true },
    changeTitle, changeHome, el("div", { class: "keys split" }, cancel, send));
  view.replaceChildren(page, el("div", { class: "dock" }, problem, buttons, change));
  picker?.start();

  let changing = null; // "revise" or "skip" while the panel is open
  function showChange(action) {
    const opener = changing === "skip" ? skip : revise;
    changing = action;
    change.hidden = !action;
    buttons.hidden = Boolean(action);
    problem.textContent = "";
    // One comment box: it moves here with whatever was already typed or said.
    (action ? changeHome : replyHome).append(reply.element);
    if (!action) {
      reply.setLabel(replyLabel);
      opener.focus();
      return;
    }
    const skipping = action === "skip";
    changeTitle.textContent = skipping ? "Skip this proposal?" : "What should change?";
    send.textContent = skipping ? "Skip proposal" : "Send changes";
    reply.setLabel(skipping ? "Add a comment (optional)" : "What should change?");
    if (skipping) send.focus();
    else reply.focus();
  }

  async function decide(action, button, busyText) {
    if (isRecording()) {
      problem.textContent = "Stop the recording first.";
      return;
    }
    if (action === "approve" && due && !due.value) {
      problem.textContent = "Choose a time for the reminder.";
      due.focus();
      return;
    }
    const body = new FormData();
    body.set("action", action);
    const recording = reply.recording();
    if (recording) body.set("audio", recording.blob, `comment.${recording.blob.type.includes("webm") ? "webm" : "m4a"}`);
    else body.set("comment", reply.text());
    if (["approve", "retry"].includes(action)) picker?.addTo(body);
    if (action === "approve" && due) body.set("proposed_at", new Date(due.value).toISOString());
    const all = [...view.querySelectorAll(".dock button:not(:disabled)")];
    const label = button.textContent;
    all.forEach(item => { item.disabled = true; });
    button.textContent = busyText;
    problem.textContent = "";
    deciding = true;
    try {
      const response = await fetch(`/v1/proposals/${encodeURIComponent(id)}/decision`, { method: "POST", body });
      if (!response.ok) throw new Error(await response.text() || "Could not save your decision.");
    } catch (error) {
      problem.textContent = error instanceof TypeError ? "Could not reach the server. Check your connection and try again." : error.message;
      button.textContent = label;
      all.forEach(item => { item.disabled = false; });
      deciding = false;
      return;
    }
    replies.delete(id);
    releasePlayers(reply.element);
    toast({
      approve: reminder ? "Reminder set." : recordOnly ? "Approved." : "Run started.",
      retry: "Run started.", skip: "Skipped.", revise: "New proposal ready.",
    }[action]);
    await refreshHistory();
    deciding = false;
    if (openedProposal !== id || currentScreen().name !== "proposal") return;
    state.decided = proposal.request_id || `note:${proposal.note_path}`;
    navigate(back, { replace: true });
  }
  approve.addEventListener("click", () => decide(retry ? "retry" : "approve", approve, retry ? "Retrying…" : "Approving…"));
  skip.addEventListener("click", () => showChange("skip"));
  revise.addEventListener("click", () => showChange("revise"));
  cancel.addEventListener("click", () => showChange(null));
  send.addEventListener("click", () => {
    if (changing === "skip") return decide("skip", send, "Skipping…");
    if (!reply.hasContent()) {
      problem.textContent = "Say or write what should change.";
      reply.focus();
      return;
    }
    decide("revise", send, "Writing a new proposal…");
  });
}

// A skipped proposal can be put back to wait for a decision.
function reopenDock(id) {
  const problem = el("p", { class: "message error", role: "alert" });
  const reopen = el("button", { class: "key", type: "button" }, "Reopen proposal");
  reopen.addEventListener("click", async () => {
    reopen.disabled = true;
    problem.textContent = "";
    try {
      const response = await fetch(`/v1/proposals/${encodeURIComponent(id)}/decision`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: "reopen" }),
      });
      if (!response.ok) throw new Error(await response.text() || "Could not reopen the proposal.");
    } catch (error) {
      problem.textContent = error instanceof TypeError ? "Could not reach the server. Check your connection and try again." : error.message;
      reopen.disabled = false;
      return;
    }
    toast("Reopened.");
    refreshHistory();
    if (openedProposal === id && currentScreen().name === "proposal") openProposal(id);
  });
  return el("div", { class: "dock" }, problem, el("div", { class: "keys" }, reopen));
}

function sourceText(proposal) {
  if (!proposal.request_id) return `From ${proposal.note_path || "your vault"}`;
  const capture = state.captures.find(item => item.requestId === proposal.request_id) ||
    (jobs.get(proposal.request_id) && captureFromJob(jobs.get(proposal.request_id))) ||
    state.sent.find(item => item.requestId === proposal.request_id);
  const text = capture && captureText(capture);
  return text ? `“${text.length > 280 ? `${text.slice(0, 280)}…` : text}”` : "From one of your captures";
}

// ---- Keeping up with the server

async function refresh() {
  await pump(state.retentionDays).catch(() => {});
  state.captures = await allCaptures();
  draw();
}

let readingHistory = null;
let historyReadAt = 0;
function refreshHistory() {
  readingHistory ||= (async () => {
    historyReadAt = Date.now();
    const [proposals, sent] = await Promise.allSettled([fetchProposals(), fetchSent(state.retentionDays)]);
    if (proposals.status === "fulfilled") state.proposals = proposals.value || [];
    if (sent.status === "fulfilled") state.sent = sent.value;
    state.serverError = [proposals, sent].some(result => result.status === "rejected");
    draw();
    followProposal();
  })().finally(() => { readingHistory = null; });
  return readingHistory;
}

async function tick() {
  if (updated && canReload()) return window.location.reload();
  await refresh();
  refreshThreads();
  if (document.visibilityState !== "visible") return;
  // Elsewhere only the count needs it, unless the owner is following a note just sent.
  const watched = currentScreen().name !== "capture" || state.latest;
  if (Date.now() - historyReadAt >= (watched ? HISTORY_WATCHED_MS : HISTORY_MS)) refreshHistory();
}

const hasDraft = () => isRecording() || Boolean(voice) || forwardComment.hasContent() ||
  Boolean($("#capture-text").value.trim() || $("#forwarded-text").value.trim()) ||
  [...replies.values()].some(reply => reply.hasContent());

// A new version has taken over from the one this page came from, so the page is out of date.
let updated = false;
if (navigator.serviceWorker?.controller) {
  navigator.serviceWorker.addEventListener("controllerchange", () => { updated = true; });
}
// Reloading must not lose or interrupt anything. A proposal can hold choices that aren't sent yet.
const canReload = () => !hasDraft() && !deciding && currentScreen().name !== "proposal" &&
  !isPlaying(document) && !document.activeElement?.matches("input, textarea, select");

// A push the app was opened for without a notification click: go to its page once.
async function openRecordedPushTarget() {
  if (!window.PushTarget || hasDraft()) return;
  try {
    const target = await window.PushTarget.read();
    if (!target) return;
    await window.PushTarget.clear(target.url);
    const url = new URL(target.url);
    if (url.origin === window.location.origin && url.href !== window.location.href) navigate(url.pathname + url.search);
  } catch (_error) {
    // Opening the notification's page is a convenience; capture keeps working without it.
  }
}

// ---- Notifications

const push = { registration: null, publicKey: null, subscription: null };

function decodeKey(text) {
  const padded = text.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(text.length / 4) * 4, "=");
  return Uint8Array.from(atob(padded), character => character.charCodeAt(0));
}

function sameKey(buffer, expected) {
  if (!buffer) return true;
  const actual = new Uint8Array(buffer);
  return actual.length === expected.length && actual.every((byte, index) => byte === expected[index]);
}

async function fetchPublicKey() {
  const response = await fetch("/v1/web-push/public-key", { cache: "no-store" });
  if (!response.ok) throw new Error("The intake did not provide a notification key");
  const payload = await response.json();
  if (typeof payload.public_key !== "string") throw new Error("The intake sent no notification key");
  push.publicKey = payload.public_key;
  return payload.public_key;
}

async function sendSubscription(method, subscription) {
  const response = await fetch("/v1/web-push/subscriptions", {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(method === "POST" ? subscription.toJSON() : { endpoint: subscription.endpoint }),
  });
  if (!response.ok) throw new Error("The intake did not accept the change");
}

async function drawNotifications() {
  const button = $("#notifications-toggle");
  push.subscription = await push.registration.pushManager.getSubscription();
  const permission = Notification.permission;
  const on = permission === "granted" && Boolean(push.subscription);
  button.disabled = permission === "denied";
  button.textContent = on ? "Turn off notifications" : "Turn on notifications";
  $("#notifications-status").textContent = permission === "denied"
    ? "Notifications are blocked. Allow them for this app in your device settings."
    : `Notifications are ${on ? "on" : "off"} for this device.`;
}

async function enableNotifications() {
  // Ask first and synchronously from the tap; iOS only shows the prompt for a user gesture.
  const permission = Notification.permission === "granted" ? "granted" : await Notification.requestPermission();
  if (permission !== "granted") return;
  const key = decodeKey(push.publicKey || await fetchPublicKey());
  const manager = push.registration.pushManager;
  let subscription = await manager.getSubscription();
  if (subscription && !sameKey(subscription.options?.applicationServerKey, key)) {
    await subscription.unsubscribe();
    subscription = null;
  }
  if (!subscription) subscription = await manager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
  try {
    await sendSubscription("POST", subscription);
  } catch (error) {
    await subscription.unsubscribe();
    throw error;
  }
}

async function disableNotifications() {
  const subscription = push.subscription || await push.registration.pushManager.getSubscription();
  if (!subscription) return;
  await sendSubscription("DELETE", subscription);
  await subscription.unsubscribe();
}

async function toggleNotifications() {
  const turningOff = Boolean(push.subscription) && Notification.permission === "granted";
  $("#notifications-toggle").disabled = true;
  showMessage("#notifications-message", "");
  try {
    if (turningOff) await disableNotifications();
    else await enableNotifications();
  } catch (error) {
    showMessage("#notifications-message", `Could not ${turningOff ? "turn off" : "turn on"} notifications: ${error.message}`, true);
  }
  await drawNotifications();
}

async function startNotifications() {
  const section = $("#notifications");
  try {
    push.registration = await navigator.serviceWorker.ready;
    section.hidden = false;
    $("#notifications-toggle").addEventListener("click", toggleNotifications);
    await drawNotifications();
    if (push.subscription && Notification.permission === "granted") {
      // Re-sending is idempotent and restores a subscription the intake dropped.
      await sendSubscription("POST", push.subscription).catch(() => {});
    }
    fetchPublicKey().catch(() => {});
  } catch (_error) {
    section.hidden = true;
  }
}

// ---- Start

// Keep the app inside the part of the screen the keyboard leaves free.
function followKeyboard() {
  const viewport = window.visualViewport;
  if (!viewport) return;
  const fit = () => {
    if (viewport.scale > 1.01) return;
    const covered = window.innerHeight - viewport.height > 120;
    const root = document.documentElement.style;
    root.setProperty("--app-height", covered ? `${viewport.height}px` : "100dvh");
    root.setProperty("--app-top", covered ? `${viewport.offsetTop}px` : "0px");
  };
  viewport.addEventListener("resize", fit);
  viewport.addEventListener("scroll", fit);
}

async function start() {
  forwardComment = composer({ label: "Why are you keeping this?", onChange: readyButtons });
  $("#forward-comment").append(forwardComment.element);
  for (const button of document.querySelectorAll(".panel .icon-button")) button.append(icon("close"));
  $("#view-note .icon-button").append(icon("back"));
  $("#view-note .icon-button").dataset.back = "";
  drawSlab("ready");
  followKeyboard();

  $("#record-slab").addEventListener("click", () => (isRecording() ? stopRecording() : startRecording()));
  $("#continue-recording").addEventListener("click", () => { if (!isRecording()) startRecording(voice); });
  $("#stay-awake").addEventListener("click", keepAwake);
  $("#discard-recording").addEventListener("click", discardRecording);
  $("#send-recording").addEventListener("click", sendVoice);
  $("#send-capture").addEventListener("click", sendTyped);
  $("#send-forward").addEventListener("click", sendForward);
  $("#read-clipboard").addEventListener("click", readClipboard);
  $("#capture-text").addEventListener("input", readyButtons);
  $("#forwarded-text").addEventListener("input", readyButtons);
  $("#clear-search").append(icon("close"));
  $("#history-search").addEventListener("input", event => search(event.target.value));
  // Results appear while typing, so the keyboard's search key only has to put the keyboard away.
  $("#history-search").addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.isComposing) event.target.blur();
  });
  $("#clear-search").addEventListener("click", () => {
    $("#history-search").value = "";
    search("");
    $("#history-search").focus();
  });
  for (const button of document.querySelectorAll("[data-screen]")) {
    button.addEventListener("click", () => { stopRecording(); showPanel(button.dataset.screen); });
  }
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.addEventListener("click", () => {
      chooseTab(button.dataset.tab);
      window.history.replaceState(window.history.state, "", `/history#${tab}`);
      $("#history-scroll").scrollTop = 0;
      draw();
    });
  }
  window.addEventListener("popstate", () => showScreen());

  const params = new URLSearchParams(window.location.search);
  const handoff = params.get("forwarded_text") ?? params.get("text");
  if (handoff !== null) {
    $("#forwarded-text").value = handoff;
    showPanel("forward");
    readyButtons();
  }

  await openOutbox();
  try {
    const response = await fetch("/capture-settings.json", { cache: "no-store" });
    if (response.ok) {
      const settings = await response.json();
      if (Number.isInteger(settings.retention_days) && settings.retention_days > 0) state.retentionDays = settings.retention_days;
      state.sessionSchemes = settings.session_link_schemes || [];
      state.webPush = settings.web_push === true;
      state.deleteNotes = settings.delete_notes === true;
    }
    $("#retention-message").textContent = `Recordings can be played on this device for ${state.retentionDays} days after they finish.`;
  } catch (_error) {
    // The shell and default retention remain usable offline.
  }
  state.captures = await allCaptures();
  const kept = await keptRecordings();
  if (kept.length && !isRecording()) {
    const result = kept.length > 1 ? await joinParts(...kept) : kept[0];
    reviewRecording(result);
    showMessage("#capture-message", result.apart ? APART : "Your last recording wasn’t sent. Continue it, send it or discard it.");
  }
  showScreen({ focus: false });
  await openRecordedPushTarget();
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/service-worker.js", { scope: "/" }).catch(() => {});
  if (state.webPush && "serviceWorker" in navigator && "PushManager" in window && "Notification" in window) startNotifications();

  refreshHistory();
  await tick();
  window.setInterval(tick, PUMP_MS);
  window.addEventListener("focus", refreshHistory);
  window.addEventListener("online", refresh);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    refreshHistory();
    openRecordedPushTarget();
    // An app brought back from the background isn't loaded again, so look for a new version here.
    navigator.serviceWorker?.getRegistration().then(found => found?.update()).catch(() => {});
  });
}

start().catch(error => showMessage("#capture-message", `The app could not start: ${error.message}`, true));
