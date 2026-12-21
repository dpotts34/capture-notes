"use strict";

const DATABASE = "capture-outbox";
const STORE = "captures";
const RETRY_MS = 1500;
const STATUS_LABELS = {
  received: "Received",
  archived: "Saving audio",
  transcribing: "Transcribing",
  formatting: "Formatting",
  writing: "Writing note",
  completed: "Done",
  failed: "Failed",
};

let database;
let retentionDays = 30;
let pumping = null;
let threadRefreshAt = 0;
let recorder = null;
let recorderStream = null;
let recordingChunks = [];
let voiceBlob = null;
let commentAudioBlob = null;
let previewUrls = new Map();
let webPushOffered = false;

function selectedThread(select) {
  return select.value === "new" ? crypto.randomUUID() : select.value;
}

function blobExtension(blob) {
  return blob.type.includes("mp4") ? "mp4" : "webm";
}

function showPreview(audio, blob) {
  const old = audio.dataset.objectUrl;
  if (old) URL.revokeObjectURL(old);
  if (!blob) {
    audio.removeAttribute("src");
    audio.hidden = true;
    delete audio.dataset.objectUrl;
    return;
  }
  const url = URL.createObjectURL(blob);
  audio.dataset.objectUrl = url;
  audio.src = url;
  audio.hidden = false;
}

async function startRecording(kind) {
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
    document.querySelector(kind === "voice" ? "#record-message" : "#forward-message").textContent =
      "Audio recording is not available in this browser.";
    return;
  }
  try {
    recorderStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const mimeType = ["audio/mp4", "audio/webm"].find(type => MediaRecorder.isTypeSupported(type));
    recorder = new MediaRecorder(recorderStream, mimeType ? { mimeType } : undefined);
    recordingChunks = [];
    recorder.addEventListener("dataavailable", event => {
      if (event.data.size) recordingChunks.push(event.data);
    });
    recorder.addEventListener("stop", () => {
      const blob = new Blob(recordingChunks, { type: recorder.mimeType || recordingChunks[0]?.type || "application/octet-stream" });
      if (kind === "voice") {
        voiceBlob = blob;
        showPreview(document.querySelector("#recording-preview"), blob);
        document.querySelector("#send-recording").disabled = !blob.size;
        document.querySelector("#stop-recording").disabled = true;
        document.querySelector("#start-recording").disabled = false;
        document.querySelector("#record-message").textContent = "Recording ready.";
      } else {
        commentAudioBlob = blob;
        document.querySelector("#forward-comment").value = "";
        showPreview(document.querySelector("#comment-preview"), blob);
        document.querySelector("#stop-comment-recording").disabled = true;
        document.querySelector("#start-comment-recording").disabled = false;
        document.querySelector("#forward-message").textContent = "Spoken comment ready.";
      }
      recorderStream?.getTracks().forEach(track => track.stop());
      recorderStream = null;
      recorder = null;
    });
    recorder.start();
    const prefix = kind === "voice" ? "recording" : "comment";
    document.querySelector(`#start-${prefix === "recording" ? "recording" : "comment-recording"}`).disabled = true;
    document.querySelector(`#stop-${prefix === "recording" ? "recording" : "comment-recording"}`).disabled = false;
    document.querySelector(kind === "voice" ? "#record-message" : "#forward-message").textContent = "Recording…";
  } catch (_error) {
    recorderStream?.getTracks().forEach(track => track.stop());
    recorderStream = null;
    document.querySelector(kind === "voice" ? "#record-message" : "#forward-message").textContent =
      "Could not access the microphone. Check microphone permission and try again.";
  }
}

function stopRecording() {
  if (recorder?.state === "recording") recorder.stop();
}

function openDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1);
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(STORE)) {
        request.result.createObjectStore(STORE, { keyPath: "requestId" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function allCaptures() {
  return new Promise((resolve, reject) => {
    const request = database.transaction(STORE, "readonly").objectStore(STORE).getAll();
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function saveCapture(capture) {
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE, "readwrite");
    transaction.objectStore(STORE).put(capture);
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error);
  });
}

function deleteCapture(requestId) {
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE, "readwrite");
    transaction.objectStore(STORE).delete(requestId);
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(transaction.error);
  });
}

function finishedAt(capture) {
  if (capture.completedAt) return new Date(capture.completedAt).getTime();
  if (capture.status === "failed" && capture.updatedAt) return new Date(capture.updatedAt).getTime();
  return null;
}

async function pruneExpired() {
  const cutoff = Date.now() - retentionDays * 24 * 60 * 60 * 1000;
  const captures = await allCaptures();
  for (const capture of captures) {
    const completed = finishedAt(capture);
    if (completed !== null && Number.isFinite(completed) && completed < cutoff) {
      await deleteCapture(capture.requestId);
    }
  }
}

function displayStatus(capture) {
  if (!capture.received) return "Waiting to send";
  return STATUS_LABELS[capture.status] || capture.status || "Received";
}

function makeExport(capture, field = "audioBlob") {
  const audioBlob = capture[field];
  const blob = audioBlob || new Blob([capture.text || capture.forwardedText || ""], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `capture-${capture.requestId}${field === "commentAudioBlob" ? "-comment" : ""}.${audioBlob ? blobExtension(audioBlob) : "txt"}`;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// A notification links to /?capture=<id>: mark that capture, and scroll to it once.
const requestedCapture = new URLSearchParams(window.location.search).get("capture");
let requestedCaptureShown = false;

function showRequestedCapture() {
  if (requestedCaptureShown || !requestedCapture) return;
  const item = [...document.querySelectorAll("#capture-list [data-request-id]")]
    .find(candidate => candidate.dataset.requestId === requestedCapture);
  if (!item) return;
  requestedCaptureShown = true;
  item.scrollIntoView({ block: "center" });
}

async function render() {
  const captures = (await allCaptures()).sort((a, b) => b.createdAt.localeCompare(a.createdAt));
  const list = document.querySelector("#capture-list");
  const waiting = captures.filter(capture => !capture.received).length;
  document.querySelector("#waiting-count").textContent = `${waiting} waiting`;
  document.querySelector("#empty-state").hidden = captures.length > 0;
  const retainedPreviewUrls = new Set();
  list.replaceChildren();
  for (const capture of captures) {
    const item = document.createElement("li");
    item.className = "capture";
    item.dataset.requestId = capture.requestId;
    if (capture.requestId === requestedCapture) item.classList.add("capture-requested");
    const top = document.createElement("div");
    top.className = "capture-top";
    const status = document.createElement("span");
    status.className = "capture-status";
    status.textContent = displayStatus(capture);
    const date = document.createElement("time");
    date.className = "capture-date";
    date.dateTime = capture.createdAt;
    date.textContent = new Date(capture.createdAt).toLocaleString();
    top.append(status, date);
    const preview = document.createElement("p");
    preview.className = "capture-preview";
    const text = capture.previewText || capture.text || capture.forwardedText || (capture.form === "voice" ? "Voice note" : "Forwarded text");
    preview.textContent = text.length > 220 ? `${text.slice(0, 220)}…` : text;
    item.append(top, preview);
    for (const [field, label] of [["audioBlob", "Voice note"], ["commentAudioBlob", "Spoken comment"]]) {
      if (!capture[field]) continue;
      const audio = document.createElement("audio");
      audio.controls = true;
      audio.className = "capture-playback";
      audio.setAttribute("aria-label", label);
      const key = `${capture.requestId}:${field}`;
      let url = previewUrls.get(key);
      if (!url) {
        url = URL.createObjectURL(capture[field]);
        previewUrls.set(key, url);
      }
      retainedPreviewUrls.add(key);
      audio.src = url;
      item.append(audio);
    }
    const actions = document.createElement("div");
    actions.className = "capture-actions";
    const exportButton = document.createElement("button");
    exportButton.type = "button";
    exportButton.textContent = "Export";
    exportButton.setAttribute("aria-label", `Export capture from ${date.textContent}`);
    exportButton.addEventListener("click", () => makeExport(capture));
    actions.append(exportButton);
    if (capture.commentAudioBlob) {
      const commentExportButton = document.createElement("button");
      commentExportButton.type = "button";
      commentExportButton.textContent = "Export spoken comment";
      commentExportButton.addEventListener("click", () => makeExport(capture, "commentAudioBlob"));
      actions.append(commentExportButton);
    }
    item.append(actions);
    if (capture.sendError) {
      const error = document.createElement("p");
      error.className = "capture-error";
      error.textContent = "Not sent yet. It will retry while this app is open.";
      item.append(error);
    }
    list.append(item);
  }
  for (const [key, url] of previewUrls) {
    if (!retainedPreviewUrls.has(key)) {
      URL.revokeObjectURL(url);
      previewUrls.delete(key);
    }
  }
  showRequestedCapture();
}

async function refreshThreads() {
  if (Date.now() - threadRefreshAt < 10000) return;
  threadRefreshAt = Date.now();
  try {
    const response = await fetch("./v1/threads?limit=20", { cache: "no-store" });
    if (!response.ok) return;
    const payload = await response.json();
    for (const select of document.querySelectorAll("[data-thread-choice]")) {
      const selected = select.value;
      const options = [new Option("Start a new thread", "new")];
      for (const thread of payload.threads || []) {
        const preview = (thread.preview || "").replace(/\s+/g, " ").slice(0, 46);
        options.push(new Option(preview || thread.thread_id.slice(0, 8), thread.thread_id));
      }
      select.replaceChildren(...options);
      if ([...select.options].some(option => option.value === selected)) select.value = selected;
    }
  } catch (_error) {
    // Thread selection is optional while offline; a new thread remains available.
  }
}

async function sendQueued(capture) {
  if (!navigator.onLine || capture.received) return;
  const form = new FormData();
  form.append("request_id", capture.requestId);
  form.append("thread_id", capture.threadId);
  if (capture.form === "voice") {
    form.append("audio", capture.audioBlob, `recording.${blobExtension(capture.audioBlob)}`);
  } else if (capture.form === "forwarded") {
    form.append("forwarded_text", capture.forwardedText);
    if (capture.commentAudioBlob) {
      form.append("comment_audio", capture.commentAudioBlob, `comment.${blobExtension(capture.commentAudioBlob)}`);
    } else if (capture.comment) {
      form.append("comment", capture.comment);
    }
  } else {
    form.append("text", new Blob([capture.text], { type: "text/plain;charset=utf-8" }), "typed.txt");
  }
  try {
    const response = await fetch("./v1/voice-notes", { method: "POST", body: form });
    if (!response.ok) throw new Error("Intake did not accept this capture");
    const job = await response.json();
    capture.received = true;
    capture.status = job.status || "received";
    capture.receivedAt = new Date().toISOString();
    capture.sendError = false;
    if (job.completed_at) capture.completedAt = job.completed_at;
    if (job.status === "failed") capture.updatedAt = job.updated_at;
    await saveCapture(capture);
  } catch (_error) {
    capture.sendError = true;
    await saveCapture(capture);
  }
}

async function refreshJob(capture) {
  if (!capture.received || capture.status === "completed" || capture.status === "failed") return;
  try {
    const response = await fetch(`./v1/jobs/${encodeURIComponent(capture.requestId)}`, { cache: "no-store" });
    if (!response.ok) return;
    const job = await response.json();
    capture.status = job.status;
    if (job.completed_at) capture.completedAt = job.completed_at;
    if (job.status === "failed") capture.updatedAt = job.updated_at;
    await saveCapture(capture);
  } catch (_error) {
    // Keep the last known stage and try again on the next pump.
  }
}

function pump() {
  if (pumping) return pumping;
  pumping = (async () => {
    await pruneExpired();
    const captures = await allCaptures();
    await Promise.all(captures.map(async capture => {
      if (!capture.received) await sendQueued(capture);
      else await refreshJob(capture);
    }));
    await refreshThreads();
    await render();
  })().finally(() => {
    pumping = null;
  });
  return pumping;
}

async function saveNewCapture(capture, button, message) {
  button.disabled = true;
  message.textContent = "Saving on this device…";
  try {
    const activePanel = document.querySelector('[data-panel]:not([hidden])');
    const requestId = crypto.randomUUID();
    await saveCapture({
      ...capture,
      requestId,
      threadId: selectedThread(activePanel.querySelector("[data-thread-choice]")),
      createdAt: new Date().toISOString(),
      received: false,
      status: "queued",
      sendError: false,
      completedAt: null,
    });
    message.textContent = "Saved on this device. Sending…";
    if (pumping) await pumping.catch(() => {});
    await pump();
    const saved = (await allCaptures()).find(item => item.requestId === requestId);
    message.textContent = saved?.received
      ? "Sent. Progress is shown under Recent captures."
      : "Saved on this device. It will send when the intake is reachable.";
  } catch (_error) {
    message.textContent = "Could not save this capture on the device. Please try again.";
  } finally {
    button.disabled = false;
  }
}

async function submitCapture() {
  const field = document.querySelector("#capture-text");
  const text = field.value;
  const message = document.querySelector("#compose-message");
  if (!text.trim()) {
    message.textContent = "Write a note before sending.";
    return;
  }
  await saveNewCapture({ form: "typed", text, previewText: text }, document.querySelector("#send-capture"), message);
  field.value = "";
}

async function submitVoice() {
  const message = document.querySelector("#record-message");
  if (!voiceBlob?.size) {
    message.textContent = "Record a voice note before sending.";
    return;
  }
  await saveNewCapture({ form: "voice", audioBlob: voiceBlob, previewText: "Voice note" }, document.querySelector("#send-recording"), message);
  voiceBlob = null;
  showPreview(document.querySelector("#recording-preview"), null);
  document.querySelector("#send-recording").disabled = true;
}

async function submitForward() {
  const textField = document.querySelector("#forwarded-text");
  const commentField = document.querySelector("#forward-comment");
  const message = document.querySelector("#forward-message");
  const forwardedText = textField.value;
  if (!forwardedText.trim()) {
    message.textContent = "Read the clipboard or enter forwarded text before sending.";
    return;
  }
  if (commentAudioBlob && commentField.value.trim()) {
    message.textContent = "Choose either a typed or spoken comment.";
    return;
  }
  const comment = commentField.value;
  await saveNewCapture({
    form: "forwarded",
    forwardedText,
    comment: comment.trim() ? comment : null,
    commentAudioBlob: commentAudioBlob || null,
    previewText: comment.trim() || forwardedText,
  }, document.querySelector("#send-forward"), message);
  textField.value = "";
  commentField.value = "";
  commentAudioBlob = null;
  showPreview(document.querySelector("#comment-preview"), null);
}

async function readClipboard() {
  const message = document.querySelector("#forward-message");
  try {
    if (!navigator.clipboard?.readText) throw new Error("Clipboard access unavailable");
    const text = await navigator.clipboard.readText();
    if (!text) {
      message.textContent = "The clipboard is empty.";
      return;
    }
    document.querySelector("#forwarded-text").value = text;
    message.textContent = "Clipboard text ready to forward.";
  } catch (_error) {
    message.textContent = "Could not read clipboard. Paste the text here instead.";
  }
}

function showScreen(name) {
  for (const panel of document.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== name;
  for (const button of document.querySelectorAll("[data-screen]")) {
    button.setAttribute("aria-current", button.dataset.screen === name ? "page" : "false");
  }
}

function proposalsLink() {
  // Created synchronously, before any await, so concurrent refreshes share one link.
  let link = document.querySelector("#proposals-nav");
  if (link) return link;
  const topbar = document.querySelector(".topbar");
  if (!topbar) return null;
  link = document.createElement("a");
  link.id = "proposals-nav";
  link.href = "/proposals";
  link.hidden = true;
  link.append("Proposals ");
  const badge = document.createElement("span");
  badge.id = "proposals-badge";
  badge.className = "proposal-badge";
  link.append(badge);
  topbar.append(link);
  return link;
}

async function refreshProposalBadge() {
  const link = proposalsLink();
  if (!link) return;
  try {
    const response = await fetch("/v1/proposals?status=pending", { cache: "no-store" });
    if (!response.ok) return;
    const payload = await response.json();
    if (!Number.isInteger(payload.pending_count)) return;
    document.querySelector("#proposals-badge").textContent = String(payload.pending_count);
    link.hidden = false;
  } catch (_error) {
    // Proposal navigation is optional and should not interrupt capture.
  }
}

function hasUnsentDraft() {
  return [...document.querySelectorAll("textarea")].some(field => field.value.trim()) ||
    Boolean(voiceBlob) || Boolean(commentAudioBlob) || recorder !== null;
}

// A push the app was opened for without a notification click: go to its page once.
async function openRecordedPushTarget() {
  if (!window.PushTarget || hasUnsentDraft()) return;
  try {
    const target = await PushTarget.read();
    if (!target) return;
    await PushTarget.clear(target.url);
    if (target.url !== window.location.href) window.location.assign(target.url);
  } catch (_error) {
    // Opening the notification's page is a convenience; capture keeps working without it.
  }
}

const notifications = { registration: null, publicKey: null, subscription: null };

function notificationsSupported() {
  return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
}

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
  const response = await fetch("./v1/web-push/public-key", { cache: "no-store" });
  if (!response.ok) throw new Error("The intake did not provide a notification key");
  const payload = await response.json();
  if (typeof payload.public_key !== "string") throw new Error("The intake sent no notification key");
  notifications.publicKey = payload.public_key;
  return payload.public_key;
}

async function sendSubscription(method, subscription) {
  const response = await fetch("./v1/web-push/subscriptions", {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(method === "POST" ? subscription.toJSON() : { endpoint: subscription.endpoint }),
  });
  if (!response.ok) throw new Error("The intake did not accept the change");
}

async function renderNotifications() {
  const button = document.querySelector("#notifications-toggle");
  const status = document.querySelector("#notifications-status");
  notifications.subscription = await notifications.registration.pushManager.getSubscription();
  const permission = Notification.permission;
  button.disabled = permission === "denied";
  if (permission === "denied") {
    status.textContent = "Notifications are blocked. Allow them for this app in your device settings.";
    button.textContent = "Turn on notifications";
  } else if (permission === "granted" && notifications.subscription) {
    status.textContent = "Notifications are on for this device.";
    button.textContent = "Turn off notifications";
  } else {
    status.textContent = "Notifications are off for this device.";
    button.textContent = "Turn on notifications";
  }
}

async function enableNotifications() {
  // Ask first and synchronously from the tap; iOS only shows the prompt for a user gesture.
  const permission = Notification.permission === "granted" ? "granted" : await Notification.requestPermission();
  if (permission !== "granted") return;
  const key = decodeKey(notifications.publicKey || await fetchPublicKey());
  const manager = notifications.registration.pushManager;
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
  const subscription = notifications.subscription || await notifications.registration.pushManager.getSubscription();
  if (!subscription) return;
  await sendSubscription("DELETE", subscription);
  await subscription.unsubscribe();
}

async function toggleNotifications() {
  const button = document.querySelector("#notifications-toggle");
  const message = document.querySelector("#notifications-message");
  const turningOff = Boolean(notifications.subscription) && Notification.permission === "granted";
  button.disabled = true;
  message.textContent = "";
  try {
    if (turningOff) await disableNotifications();
    else await enableNotifications();
  } catch (error) {
    message.textContent = `Could not ${turningOff ? "turn off" : "turn on"} notifications: ${error.message}`;
  }
  await renderNotifications();
}

async function startNotifications() {
  const section = document.querySelector("#notifications");
  try {
    notifications.registration = await navigator.serviceWorker.ready;
    section.hidden = false;
    document.querySelector("#notifications-toggle").addEventListener("click", toggleNotifications);
    await renderNotifications();
    if (notifications.subscription && Notification.permission === "granted") {
      // Re-sending is idempotent and restores a subscription the intake dropped.
      await sendSubscription("POST", notifications.subscription).catch(() => {});
    }
    fetchPublicKey().catch(() => {});
  } catch (_error) {
    section.hidden = true;
  }
}

async function start() {
  document.querySelector("#send-capture").addEventListener("click", submitCapture);
  document.querySelector("#send-recording").addEventListener("click", submitVoice);
  document.querySelector("#send-forward").addEventListener("click", submitForward);
  document.querySelector("#read-clipboard").addEventListener("click", readClipboard);
  document.querySelector("#start-recording").addEventListener("click", () => startRecording("voice"));
  document.querySelector("#stop-recording").addEventListener("click", stopRecording);
  document.querySelector("#start-comment-recording").addEventListener("click", () => startRecording("comment"));
  document.querySelector("#stop-comment-recording").addEventListener("click", stopRecording);
  document.querySelector("#forward-comment").addEventListener("input", () => {
    if (commentAudioBlob) {
      commentAudioBlob = null;
      showPreview(document.querySelector("#comment-preview"), null);
    }
  });
  for (const button of document.querySelectorAll("[data-screen]")) {
    button.addEventListener("click", () => showScreen(button.dataset.screen));
  }
  const params = new URLSearchParams(window.location.search);
  const handoffText = params.get("forwarded_text") ?? params.get("text");
  if (handoffText !== null) {
    document.querySelector("#forwarded-text").value = handoffText;
    showScreen("forward");
  }
  await openRecordedPushTarget();
  database = await openDatabase();
  try {
    const response = await fetch("./capture-settings.json", { cache: "no-store" });
    if (response.ok) {
      const settings = await response.json();
      if (Number.isInteger(settings.retention_days) && settings.retention_days > 0) retentionDays = settings.retention_days;
      webPushOffered = settings.web_push === true;
    }
    document.querySelector("#retention-message").textContent =
      `Captures stay on this device for ${retentionDays} days after completion.`;
  } catch (_error) {
    // The shell and default retention remain usable offline.
  }
  await pump();
  window.setInterval(pump, RETRY_MS);
  await refreshProposalBadge();
  window.setInterval(refreshProposalBadge, 30_000);
  window.addEventListener("focus", refreshProposalBadge);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      refreshProposalBadge();
      openRecordedPushTarget();
    }
  });
  window.addEventListener("online", pump);
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("./service-worker.js", { scope: "./" }).catch(() => {});
  if (webPushOffered && notificationsSupported()) startNotifications();
}

start().catch(error => {
  document.querySelector("#compose-message").textContent = `Capture app could not start: ${error.message}`;
});
