// Captures on this device: saved first, sent when the intake is reachable, then
// followed until they finish. Everything lives in IndexedDB.

import { hasSound } from "./ui.js";

const DATABASE = "capture-outbox";
const STORE = "captures";

export const STATUS_LABELS = {
  received: "Received",
  archived: "Saving audio",
  transcribing: "Transcribing",
  transcribed: "Transcribed",
  formatting: "Formatting",
  writing: "Writing note",
  notifying: "Finishing",
  completed: "Done",
  failed: "Failed",
};

let database;

export function openOutbox() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1);
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(STORE)) {
        request.result.createObjectStore(STORE, { keyPath: "requestId" });
      }
    };
    request.onsuccess = () => { database = request.result; resolve(); };
    request.onerror = () => reject(request.error);
  });
}

export function allCaptures() {
  return new Promise((resolve, reject) => {
    const request = database.transaction(STORE, "readonly").objectStore(STORE).getAll();
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function change(work) {
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE, "readwrite");
    work(transaction.objectStore(STORE));
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error);
  });
}
// Deleted while the app is open: nothing still under way may save it back.
const deleted = new Set();
export const isDeleted = id => deleted.has(id);
const saveCapture = async capture => deleted.has(capture.requestId) || change(store => store.put(capture));

// ---- The recording in progress, kept piece by piece until it is sent or discarded,
// so it survives the app being closed. A database of its own: raising the version of
// the outbox would lock out an older release.

let recordingDatabase;
function recordingPieces(mode, work) {
  recordingDatabase ||= new Promise((resolve, reject) => {
    const request = indexedDB.open("capture-recording", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("pieces", { keyPath: "index" });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  return recordingDatabase.then(opened => new Promise((resolve, reject) => {
    const transaction = opened.transaction("pieces", mode);
    const request = work(transaction.objectStore("pieces"));
    transaction.oncomplete = () => resolve(request.result);
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error);
  }));
}
// A recording that is continued has a second part, whose pieces are numbered from here.
const PART = 1_000_000;

// Failing to keep a piece must not disturb the recording itself.
export const startPart = part => recordingPieces("readwrite", pieces => pieces.delete(IDBKeyRange.lowerBound(part * PART))).catch(() => {});
export const keepPiece = (part, piece) =>
  recordingPieces("readwrite", pieces => pieces.put({ ...piece, index: part * PART + piece.index })).catch(() => {});
export const forgetRecording = () => startPart(0);
// The recording as it is now, in place of the pieces it came from.
export const keepRecording = ({ blob, seconds, bars }) => recordingPieces("readwrite", pieces => {
  pieces.clear();
  return pieces.put({ index: 0, blob, seconds, levels: bars });
}).catch(() => {});

// What was recorded but neither sent nor discarded: its one or two parts.
export async function keptRecordings() {
  const stored = await recordingPieces("readonly", pieces => pieces.getAll()).catch(() => []);
  return [0, 1].flatMap(part => {
    const all = stored.filter(piece => Math.floor(piece.index / PART) === part);
    // Audio after a missing piece cannot be played, so stop at the first gap.
    const gap = all.findIndex((piece, index) => piece.index !== part * PART + index);
    const pieces = gap < 0 ? all : all.slice(0, gap);
    if (!hasSound(pieces.map(piece => piece.blob))) return [];
    const { type } = pieces[0].blob;
    return [{
      blob: new Blob(pieces.map(piece => piece.blob), { type: type.startsWith("audio/") ? type : "audio/mp4" }),
      seconds: Math.max(1, Math.round(pieces.at(-1).seconds)),
      bars: pieces.flatMap(piece => piece.levels),
    }];
  });
}

const EXTENSIONS = ["mp4", "wav"];
export const audioName = (blob, name) => `${name}.${EXTENSIONS.find(ending => blob.type.includes(ending)) || "webm"}`;

function finishedAt(capture) {
  if (capture.completedAt) return new Date(capture.completedAt).getTime();
  if (capture.status === "failed" && capture.updatedAt) return new Date(capture.updatedAt).getTime();
  return null;
}

async function pruneExpired(retentionDays) {
  const cutoff = Date.now() - retentionDays * 24 * 60 * 60 * 1000;
  for (const capture of await allCaptures()) {
    const finished = finishedAt(capture);
    if (finished !== null && Number.isFinite(finished) && finished < cutoff) {
      await change(store => store.delete(capture.requestId));
    }
  }
}

export function displayStatus(capture) {
  if (!capture.received) return "Waiting to send";
  if (capture.status === "failed" && capture.noteSaved) return "Note saved, not finished";
  return STATUS_LABELS[capture.status] || capture.status || "Received";
}

function applyJob(capture, job) {
  capture.status = job.status;
  if (job.completed_at) capture.completedAt = job.completed_at;
  if (job.note_path) capture.notePath = job.note_path;
  if (typeof job.transcript === "string") capture.transcript = job.transcript;
  if (job.status === "failed") {
    capture.updatedAt = job.updated_at;
    capture.noteSaved = Boolean(job.note_path);
  }
}

async function send(capture) {
  if (!navigator.onLine) return;
  const form = new FormData();
  form.append("request_id", capture.requestId);
  form.append("thread_id", capture.threadId);
  if (capture.form === "voice") {
    form.append("audio", capture.audioBlob, audioName(capture.audioBlob, "recording"));
  } else if (capture.form === "forwarded") {
    form.append("forwarded_text", capture.forwardedText);
    if (capture.commentAudioBlob) {
      form.append("comment_audio", capture.commentAudioBlob, audioName(capture.commentAudioBlob, "comment"));
    } else if (capture.comment) {
      form.append("comment", capture.comment);
    }
  } else {
    form.append("text", new Blob([capture.text], { type: "text/plain;charset=utf-8" }), "typed.txt");
  }
  try {
    const response = await fetch("/v1/voice-notes", { method: "POST", body: form });
    if (!response.ok) throw new Error("Intake did not accept this capture");
    const job = await response.json();
    capture.received = true;
    applyJob(capture, { ...job, status: job.status || "received" });
    capture.sendError = false;
  } catch (_error) {
    if (capture.sendError) return;
    capture.sendError = true;
  }
  await saveCapture(capture);
}

// Raise this to make every device read its finished captures once more.
const DETAILS_VERSION = 2;

// What the server knows that this copy lacks: progress, or, for a finished
// capture stored by an earlier version, what was said and where its note is.
const needsJob = capture =>
  !["completed", "failed"].includes(capture.status) ||
  (capture.status === "failed" && capture.noteSaved === undefined) ||
  (capture.status === "completed" && capture.detailsRead !== DETAILS_VERSION);

async function refreshJob(capture) {
  if (!needsJob(capture)) return;
  try {
    const response = await fetch(`/v1/jobs/${encodeURIComponent(capture.requestId)}`, { cache: "no-store" });
    if (response.ok) applyJob(capture, await response.json());
    else if (response.status !== 404 || capture.status !== "completed") return;
    if (capture.status === "completed") capture.detailsRead = DETAILS_VERSION;
    await saveCapture(capture);
  } catch (_error) {
    // Keep the last known stage and try again on the next pump.
  }
}

let pumping = null;
export function pump(retentionDays) {
  if (pumping) return pumping;
  pumping = (async () => {
    await pruneExpired(retentionDays);
    await Promise.all((await allCaptures()).map(capture => (capture.received ? refreshJob(capture) : send(capture))));
  })().finally(() => { pumping = null; });
  return pumping;
}
const settled = () => (pumping ? pumping.catch(() => {}) : undefined);

// Stores the capture and returns its ID; sending is the caller's next pump.
export async function addCapture(capture) {
  const requestId = crypto.randomUUID();
  await saveCapture({
    ...capture,
    requestId,
    threadId: capture.threadId || crypto.randomUUID(),
    createdAt: new Date().toISOString(),
    received: false,
    status: "queued",
    sendError: false,
    completedAt: null,
  });
  await settled();
  return requestId;
}

// The latest captures the server has, whichever device or shortcut sent them. These are
// only listed, with the start of their text; opening one reads the rest. A search lists
// those that contain every word, with the text around the first.
export async function fetchSent(retentionDays, search = "") {
  const query = new URLSearchParams({ limit: 200, ...(search && { q: search }) });
  const response = await fetch(`/v1/jobs?${query}`, { cache: "no-store" });
  if (!response.ok) throw new Error("Could not load captures.");
  const cutoff = Date.now() - retentionDays * 24 * 60 * 60 * 1000;
  return (await response.json()).jobs.map(job => ({
    requestId: job.request_id, form: job.form, status: job.status, notePath: job.note_path, noteSaved: Boolean(job.note_path),
    previewText: job.preview, createdAt: job.created_at, updatedAt: job.updated_at, received: true, elsewhere: true,
    // An old failure is history, not something waiting for the owner.
    old: new Date(job.updated_at).getTime() < cutoff,
  }));
}

export async function retryCapture(capture) {
  const response = await fetch(`/v1/jobs/${encodeURIComponent(capture.requestId)}/retry`, { method: "POST" });
  // 409: it is no longer failed, so just catch up with it.
  if (!response.ok && response.status !== 409) throw new Error("The intake did not accept the retry");
  if (capture.elsewhere) return;
  // Let a refresh that read the old state finish first, or it would save it back.
  await settled();
  const { noteSaved, ...rest } = capture;
  await saveCapture({ ...rest, status: "received" });
}

// Deletes the capture everywhere: on the server, when it got there, then on this device.
// Returns whether its vault note was deleted too.
export async function deleteCapture(capture, withNote) {
  await settled(); // it may be on its way right now
  const copy = (await allCaptures()).find(item => item.requestId === capture.requestId);
  let noteDeleted = false;
  if (!copy || copy.received) {
    const response = await fetch(`/v1/jobs/${encodeURIComponent(capture.requestId)}${withNote ? "?note=true" : ""}`, { method: "DELETE" });
    if (response.status === 409) throw new Error("An agent or the server is still working on this. Try again when it has finished.");
    if (!response.ok && response.status !== 404) throw new Error("The server could not delete this. Try again later.");
    noteDeleted = response.ok && (await response.json()).note_deleted;
  }
  deleted.add(capture.requestId);
  await change(store => store.delete(capture.requestId));
  return noteDeleted;
}

export function exportCapture(capture, field = "audioBlob") {
  const audio = capture[field];
  const blob = audio || new Blob([capture.text || capture.forwardedText || ""], { type: "text/plain;charset=utf-8" });
  const name = `capture-${capture.requestId}${field === "commentAudioBlob" ? "-comment" : ""}`;
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = audio ? audioName(audio, name) : `${name}.txt`;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
