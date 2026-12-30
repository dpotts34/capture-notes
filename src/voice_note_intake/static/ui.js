// Small building blocks shared by the screens: elements, icons, dates, recording and playback.

export function el(tag, props = {}, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (name === "class") element.className = value;
    else if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else if (name in element && typeof value !== "string") element[name] = value;
    else element.setAttribute(name, value === true ? "" : value);
  }
  element.append(...children.flat().filter(child => child !== null && child !== undefined && child !== false));
  return element;
}

const PATHS = {
  mic: "M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3zM5 11a7 7 0 0 0 14 0M12 18v3",
  stop: "M7 7h10v10H7z",
  play: "M8 5l11 7-11 7z",
  pause: "M8 5v14M16 5v14",
  close: "M6 6l12 12M18 6L6 18",
  check: "M5 12.5l4.5 4.5L19 7.5",
  back: "M15 5l-7 7 7 7",
  clip: "M9 4h6v3H9zM9 5.5H6V20h12V5.5h-3",
  keys: "M4 6h16v12H4zM8 14h8M8 10h.01M12 10h.01M16 10h.01",
  note: "M6 3h8l4 4v14H6zM14 3v4h4M9 12h6M9 16h6",
  chat: "M4 5h16v11H10l-4 4v-4H4z",
  run: "M4 5h16v14H4zM8 10l2.5 2L8 14M13 15h3",
  clock: "M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16zM12 8v4l3 2",
};

export function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", PATHS[name]);
  svg.append(path);
  return svg;
}

let toastTimer;
export function toast(text) {
  const element = document.querySelector("#toast");
  element.textContent = text;
  element.classList.add("shown");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => element.classList.remove("shown"), 3000);
}

export function showMessage(target, text, isError = false) {
  const message = typeof target === "string" ? document.querySelector(target) : target;
  message.textContent = text;
  message.classList.toggle("error", isError);
}

export const clock = seconds =>
  `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
export const timeOf = value =>
  new Date(value).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });

export function dayOf(value) {
  const date = new Date(value);
  const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(value).setHours(0, 0, 0, 0)) / 86400000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days === -1) return "Tomorrow";
  const options = { month: "short", day: "numeric" };
  if (date.getFullYear() !== new Date().getFullYear()) options.year = "numeric";
  return date.toLocaleDateString(undefined, options);
}
export const when = value => (value ? `${dayOf(value)}, ${timeOf(value)}` : "");

// ---- Recording

const BAR_MS = 90;
const KEPT_BARS = 48;

export function shrink(levels) {
  if (levels.length <= KEPT_BARS) return levels;
  return Array.from({ length: KEPT_BARS }, (_, index) => {
    const from = Math.floor((index * levels.length) / KEPT_BARS);
    const to = Math.max(from + 1, Math.floor(((index + 1) * levels.length) / KEPT_BARS));
    return Math.max(...levels.slice(from, to));
  });
}

export function drawWave(target, levels) {
  target.replaceChildren(...levels.map(level => {
    const bar = document.createElement("i");
    bar.style.height = `${Math.max(6, Math.round(level * 100))}%`;
    return bar;
  }));
}

export function recordingSupported() {
  return Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
}

// The microphone's loudness, 0 to 1. Only drawn; recording works without it.
function levelMeter(stream) {
  try {
    const context = new (window.AudioContext || window.webkitAudioContext)();
    context.resume?.().catch(() => {});
    const analyser = context.createAnalyser();
    analyser.fftSize = 1024;
    context.createMediaStreamSource(stream).connect(analyser);
    const samples = new Uint8Array(analyser.fftSize);
    return {
      read() {
        analyser.getByteTimeDomainData(samples);
        let sum = 0;
        for (const sample of samples) sum += ((sample - 128) / 128) ** 2;
        return Math.min(1, Math.sqrt(sum / samples.length) * 4);
      },
      close: () => context.close().catch(() => {}),
    };
  } catch (_error) {
    return { read: () => 0, close() {} };
  }
}

let current = null;
export const isRecording = () => current !== null;
export const stopRecording = () => current?.stop();
// Ask again to hold the screen on. A refusal reaches onAwake(false).
export const keepAwake = () => current?.keepAwake?.();

const PIECE_MS = 2000;
const STOP_GRACE_MS = 2000;
// Cut off early, a recording can be only the start of a file, with no sound in it yet.
export const hasSound = pieces => pieces.reduce((total, piece) => total + piece.size, 0) > 1024;

// Records until stop(). onTick(seconds, levels) runs while it does, onPiece gets
// each couple of seconds of audio as it is recorded, and onAwake says whether the
// screen is being held on. Resolves to { blob, seconds, levels, bars, cutOff }, with an
// empty blob when nothing was heard; levels are the bars reduced to a small picture. cutOff means it ended before stop(): phones
// take the microphone away when the screen locks or another app opens.
export async function record({ onTick, onStart, onPiece, onAwake }) {
  if (!recordingSupported()) throw new Error("Audio recording is not available in this browser.");
  // Claimed before the permission prompt, so a second tap cannot start another one.
  current = { stop() {} };
  let stream;
  let lock = null;
  let asking = false;
  let over = false;
  const holdScreen = async () => {
    if (lock || asking || over) return;
    asking = true;
    try {
      const held = await navigator.wakeLock.request("screen");
      if (over) return void held.release();
      lock = held;
      held.addEventListener("release", () => {
        lock = null;
        if (!over) onAwake?.(false);
      });
      onAwake?.(true);
    } catch (_error) {
      if (!over) onAwake?.(false); // Not supported, or refused to save power.
    } finally {
      asking = false;
    }
  };
  const letGo = () => {
    over = true;
    lock?.release().catch(() => {});
    stream?.getTracks().forEach(track => track.stop());
    current = null;
  };
  try {
    holdScreen(); // Before anything is awaited: some browsers only allow it during a tap.
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const mimeType = ["audio/mp4", "audio/webm"].find(type => MediaRecorder.isTypeSupported(type));
    const recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
    const track = stream.getAudioTracks()[0];
    const chunks = [];
    const levels = [];
    const meter = levelMeter(stream);
    let sent = 0;
    let asked = false;
    let heard = 0;
    let tickedAt = performance.now();
    recorder.addEventListener("dataavailable", event => {
      if (!event.data.size || over) return;
      onPiece?.({ index: chunks.length, blob: event.data, seconds: heard / 1000, levels: levels.slice(sent) });
      chunks.push(event.data);
      sent = levels.length;
    });
    const end = () => {
      if (recorder.state !== "inactive") recorder.stop();
      // A recorder that lost its microphone may never report that it stopped.
      setTimeout(finish, STOP_GRACE_MS);
    };
    const onMute = () => {
      if (document.hidden) end();
      else setTimeout(() => { if (track.muted) end(); }, 1000);
    };
    const onVisibility = () => {
      if (document.hidden) {
        if (recorder.state === "recording") recorder.requestData();
      } else {
        holdScreen();
        if (track.readyState === "ended") end();
        else if (track.muted) onMute();
      }
    };
    let resolveFinished;
    const finished = new Promise(resolve => { resolveFinished = resolve; });
    function finish() {
      if (over) return;
      clearInterval(ticker);
      document.removeEventListener("visibilitychange", onVisibility);
      meter.close();
      letGo();
      const type = recorder.mimeType || chunks[0]?.type || "audio/mp4";
      resolveFinished({
        blob: new Blob(asked || hasSound(chunks) ? chunks : [], { type: type.startsWith("audio/") ? type : "audio/mp4" }),
        seconds: Math.max(1, Math.round(heard / 1000)),
        levels: shrink(levels),
        bars: levels,
        cutOff: !asked,
      });
    }
    recorder.addEventListener("stop", finish);
    recorder.addEventListener("error", end);
    track.addEventListener("ended", end);
    track.addEventListener("mute", onMute);
    document.addEventListener("visibilitychange", onVisibility);
    current = { stop: () => { asked = true; end(); }, keepAwake: holdScreen };
    recorder.start(PIECE_MS);
    const ticker = setInterval(() => {
      // Time the phone spent asleep was not recorded, so a long gap hardly counts.
      const now = performance.now();
      heard += Math.min(now - tickedAt, 1000);
      tickedAt = now;
      levels.push(meter.read());
      onTick?.(heard / 1000, levels);
    }, BAR_MS);
    onStart?.();
    return await finished;
  } catch (_error) {
    letGo();
    throw new Error("Could not access the microphone. Check microphone permission and try again.");
  }
}

const JOINED_RATE = 16000; // What speech recognition listens at.
const JOINED_MAX_SECONDS = 1600; // About 50 MB, the usual upload limit.

// One recording from two. Two files cannot be put end to end, so both are decoded
// and written as one WAV. Throws rather than return less than was recorded.
export async function joinRecordings(...parts) {
  if (parts.reduce((total, part) => total + part.seconds, 0) > JOINED_MAX_SECONDS) throw new Error("Too long to join");
  const context = new OfflineAudioContext(1, 1, JOINED_RATE);
  const decoded = [];
  for (const { blob, seconds } of parts) {
    const audio = await context.decodeAudioData(await blob.arrayBuffer());
    // A cut-off recording can lack its last piece, but not more than that.
    if (audio.duration < seconds * 0.9 - 3) throw new Error("Only partly readable");
    decoded.push(audio.getChannelData(0));
  }
  const length = decoded.reduce((total, samples) => total + samples.length, 0);
  const view = new DataView(new ArrayBuffer(44 + length * 2));
  const word = (at, text) => [...text].forEach((letter, index) => view.setUint8(at + index, letter.charCodeAt(0)));
  word(0, "RIFF");
  view.setUint32(4, 36 + length * 2, true);
  word(8, "WAVEfmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // one channel
  view.setUint32(24, JOINED_RATE, true);
  view.setUint32(28, JOINED_RATE * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  word(36, "data");
  view.setUint32(40, length * 2, true);
  let at = 44;
  for (const samples of decoded) {
    for (const sample of samples) {
      view.setInt16(at, Math.max(-1, Math.min(1, sample)) * 32767, true);
      at += 2;
    }
  }
  const bars = parts.flatMap(part => part.bars);
  return { blob: new Blob([view], { type: "audio/wav" }), seconds: Math.max(1, Math.floor(length / JOINED_RATE)), bars, levels: shrink(bars) };
}

// ---- Playback

// Release the audio a view was holding before its elements are replaced.
export function releasePlayers(root) {
  for (const audio of root.querySelectorAll("audio")) {
    audio.pause();
    URL.revokeObjectURL(audio.src);
  }
}
export const isPlaying = root => [...root.querySelectorAll("audio")].some(audio => !audio.paused);

export function player({ blob, seconds, levels, label }) {
  const audio = el("audio", { preload: "metadata", src: URL.createObjectURL(blob) });
  const length = () => (Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : seconds || 0);
  const button = el("button", { class: "icon-button", type: "button", "aria-label": `Play ${label}` }, icon("play"));
  const seek = el("input", { type: "range", min: "0", max: "1000", value: "0", step: "1", "aria-label": `Position in ${label}` });
  const time = el("span", { class: "digits" });
  const track = el("span", { class: "track" });
  if (levels?.length) {
    const wave = el("span", { class: "wave", "aria-hidden": "true" });
    drawWave(wave, levels);
    track.append(wave);
    track.classList.add("has-wave");
  }
  track.append(seek);
  const show = () => {
    const total = length();
    const part = total ? audio.currentTime / total : 0;
    seek.value = String(Math.round(part * 1000));
    seek.setAttribute("aria-valuetext", clock(audio.currentTime));
    track.style.setProperty("--played", String(part));
    time.textContent = clock(audio.paused && !audio.currentTime ? total : audio.currentTime);
  };
  const state = () => {
    button.replaceChildren(icon(audio.paused ? "play" : "pause"));
    button.setAttribute("aria-label", `${audio.paused ? "Play" : "Pause"} ${label}`);
    show();
  };
  button.addEventListener("click", () => {
    if (!audio.paused) return audio.pause();
    for (const other of document.querySelectorAll("audio")) if (other !== audio) other.pause();
    audio.play().catch(() => toast("This recording could not be played."));
  });
  seek.addEventListener("input", () => {
    const total = length();
    if (total) audio.currentTime = (Number(seek.value) / 1000) * total;
    show();
  });
  for (const name of ["play", "pause", "ended"]) audio.addEventListener(name, state);
  for (const name of ["timeupdate", "loadedmetadata"]) audio.addEventListener(name, show);
  audio.addEventListener("ended", () => { audio.currentTime = 0; });
  show();
  return el("div", { class: "player" }, audio, button, track, time);
}

// ---- A comment that is either typed or spoken

export function composer({ label, onChange = () => {} }) {
  let recording = null;
  const field = el("textarea", { rows: "1", maxlength: "1048576", autocapitalize: "sentences" });
  const mic = el("button", { class: "key square", type: "button", "aria-label": "Record spoken comment" }, icon("mic"));
  const typed = el("div", { class: "composer-row" }, field, mic);
  const timer = el("span", { class: "digits" }, "0:00");
  const wave = el("span", { class: "wave", "aria-hidden": "true" });
  const stop = el("button", { class: "key square", type: "button", "aria-label": "Stop recording" }, icon("stop"));
  const live = el("div", { class: "composer-row", hidden: true }, el("div", { class: "live" }, timer, wave), stop);
  const kept = el("div", { class: "composer-row", hidden: true });
  const message = el("p", { class: "message", role: "status", "aria-live": "polite" });
  const element = el("div", { class: "composer" }, typed, live, kept, message);

  function show(part) {
    for (const row of [typed, live, kept]) row.hidden = row !== part;
  }
  function changed() {
    // One comment is either typed or spoken, so the mic steps aside for typed text.
    mic.hidden = Boolean(field.value.trim());
    field.style.height = "auto";
    if (field.value) field.style.height = `${Math.min(field.scrollHeight + 2, 200)}px`;
    onChange();
  }
  function setRecording(value) {
    releasePlayers(kept);
    recording = value;
    if (!value) {
      kept.replaceChildren();
      show(typed);
    } else {
      const remove = el("button", { class: "key square", type: "button", "aria-label": "Remove recording" }, icon("close"));
      remove.addEventListener("click", () => { setRecording(null); field.focus(); });
      kept.replaceChildren(player({ ...value, label: "spoken comment" }), remove);
      show(kept);
    }
    changed();
  }
  field.addEventListener("input", changed);
  stop.addEventListener("click", stopRecording);
  mic.addEventListener("click", async () => {
    if (isRecording()) return;
    showMessage(message, "");
    try {
      const result = await record({
        onStart: () => { show(live); stop.focus(); },
        onTick: (seconds, levels) => {
          timer.textContent = clock(seconds);
          drawWave(wave, levels.slice(-32));
        },
      });
      setRecording(result.blob.size ? result : null);
      if (!result.blob.size) showMessage(message, "Nothing was recorded.", true);
      else if (result.cutOff) showMessage(message, `The recording was cut off at ${clock(result.seconds)}. Everything before that is here.`);
    } catch (error) {
      show(typed);
      showMessage(message, error.message, true);
    }
  });
  function setLabel(text) {
    field.setAttribute("aria-label", text);
    field.placeholder = text;
  }
  setLabel(label);
  return {
    element,
    setLabel,
    focus: () => (recording ? kept.querySelector("button")?.focus() : field.focus()),
    text: () => field.value,
    recording: () => recording,
    hasContent: () => Boolean(field.value.trim() || recording || !live.hidden),
    clear() {
      field.value = "";
      showMessage(message, "");
      setRecording(null);
    },
  };
}
