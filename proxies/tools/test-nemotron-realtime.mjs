#!/usr/bin/env node
import fs from "node:fs";
import { performance } from "node:perf_hooks";

const [url = "ws://127.0.0.1:8766/v1/realtime", wavPath, paceArg = "0"] = process.argv.slice(2);
if (!wavPath) {
  console.error("Usage: node test-nemotron-realtime.mjs [ws_url] AUDIO.wav [pace_ms]");
  process.exit(2);
}

function parseWav(path) {
  const b = fs.readFileSync(path);
  if (b.toString("ascii", 0, 4) !== "RIFF" || b.toString("ascii", 8, 12) !== "WAVE") {
    throw new Error("Input is not a RIFF/WAVE file");
  }
  let pos = 12;
  let fmt;
  let pcm;
  while (pos + 8 <= b.length) {
    const id = b.toString("ascii", pos, pos + 4);
    const size = b.readUInt32LE(pos + 4);
    const data = pos + 8;
    if (id === "fmt ") {
      fmt = {
        audioFormat: b.readUInt16LE(data),
        channels: b.readUInt16LE(data + 2),
        sampleRate: b.readUInt32LE(data + 4),
        bitsPerSample: b.readUInt16LE(data + 14),
      };
    } else if (id === "data") {
      pcm = b.subarray(data, data + size);
    }
    pos = data + size + (size & 1);
  }
  if (!fmt || !pcm) throw new Error("WAV lacks fmt or data chunk");
  if (fmt.audioFormat !== 1 || fmt.channels !== 1 || fmt.bitsPerSample !== 16) {
    throw new Error(`Expected mono PCM16 WAV; got format=${fmt.audioFormat}, channels=${fmt.channels}, bits=${fmt.bitsPerSample}`);
  }
  return { ...fmt, pcm };
}

const audio = parseWav(wavPath);
const paceMs = Number(paceArg);
const chunkMs = paceMs > 0 ? paceMs : 160;
const bytesPerChunk = Math.max(2, Math.floor(audio.sampleRate * 2 * chunkMs / 1000) & ~1);
const events = [];
const started = performance.now();
let sentAt;
let completedAt;
let resolved = false;

const ws = new WebSocket(url);
ws.binaryType = "arraybuffer";
const timeout = setTimeout(() => finish(new Error("Timed out waiting for a completed event")), 60000);

function finish(error) {
  if (resolved) return;
  resolved = true;
  clearTimeout(timeout);
  try { ws.close(); } catch {}
  if (error) {
    console.error(error.stack || error);
    process.exitCode = 1;
    return;
  }
  const deltas = events.filter(e => e.type?.endsWith(".delta"));
  const finals = events.filter(e => e.type?.endsWith(".completed"));
  console.log(JSON.stringify({
    url,
    wav: wavPath,
    sample_rate: audio.sampleRate,
    audio_seconds: audio.pcm.length / (audio.sampleRate * 2),
    pace_ms: paceMs,
    delta_count: deltas.length,
    final_count: finals.length,
    final_text: finals.at(-1)?.transcript ?? finals.at(-1)?.text ?? null,
    send_to_final_ms: completedAt - sentAt,
    connect_to_final_ms: completedAt - started,
    event_types: events.map(e => e.type),
  }, null, 2));
}

ws.addEventListener("open", () => {
  ws.send(JSON.stringify({
    type: "session.update",
    session: {
      sample_rate: audio.sampleRate,
      automatic_punctuation: true,
      word_timestamps: true,
    },
  }));
});

ws.addEventListener("message", async event => {
  if (typeof event.data !== "string") return;
  const msg = JSON.parse(event.data);
  events.push(msg);
  if (msg.type === "session.updated") {
    for (let off = 0; off < audio.pcm.length; off += bytesPerChunk) {
      const chunk = audio.pcm.subarray(off, Math.min(off + bytesPerChunk, audio.pcm.length));
      ws.send(chunk);
      if (paceMs > 0) await new Promise(r => setTimeout(r, paceMs));
    }
    sentAt = performance.now();
    ws.send(JSON.stringify({ type: "input_audio_buffer.commit" }));
  } else if (msg.type?.endsWith(".completed")) {
    completedAt = performance.now();
    finish();
  } else if (msg.type === "error") {
    finish(new Error(JSON.stringify(msg)));
  }
});

ws.addEventListener("error", event => finish(new Error(`WebSocket error: ${event.message || "unknown"}`)));
ws.addEventListener("close", event => {
  if (!resolved) finish(new Error(`WebSocket closed before completion: code=${event.code}, reason=${event.reason}`));
});
