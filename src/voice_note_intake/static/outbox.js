// Captures on this device: saved first, sent when the intake is reachable, then
// followed until they finish. Everything lives in IndexedDB.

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
const saveCapture = capture => change(store => store.put(capture));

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
// Failing to keep a piece must not disturb the recording itself.
export const keepPiece = piece => recordingPieces("readwrite", pieces => pieces.put(piece)).catch(() => {});
export const forgetRecording = () => recordingPieces("readwrite", pieces => pieces.clear()).catch(() => {});

export async function keptRecording() {
  const stored = await recordingPieces("readonly", pieces => pieces.getAll()).catch(() => []);
  // Audio after a missing piece cannot be played, so stop at the first gap.
  const gap = stored.findIndex((piece, index) => piece.index !== index);
  const pieces = gap < 0 ? stored : stored.slice(0, gap);
  if (!pieces.length) return null;
  const { type } = pieces[0].blob;
  return {
    blob: new Blob(pieces.map(piece => piece.blob), { type: type.startsWith("audio/") ? type : "audio/mp4" }),
    seconds: Math.max(1, Math.round(pieces.at(-1).seconds)),
    levels: pieces.flatMap(piece => piece.levels),
  };
}

export const audioName = (blob, name) => `${name}.${blob.type.includes("mp4") ? "mp4" : "webm"}`;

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

export async function retryCapture(capture) {
  const response = await fetch(`/v1/jobs/${encodeURIComponent(capture.requestId)}/retry`, { method: "POST" });
  // 409: it is no longer failed, so just catch up with it.
  if (!response.ok && response.status !== 409) throw new Error("The intake did not accept the retry");
  // Let a refresh that read the old state finish first, or it would save it back.
  await settled();
  const { noteSaved, ...rest } = capture;
  await saveCapture({ ...rest, status: "received" });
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
