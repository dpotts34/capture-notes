// Proposals, and how they join the captures they came from into one history.
import { displayStatus } from "./outbox.js";
import { when } from "./ui.js";

export const KIND = {
  research_note: "Research note",
  learning_material: "Learning material",
  project_update: "Project update",
  reminder: "Reminder",
};
export const RESULT = {
  research_note: "Research note ready",
  learning_material: "Learning material ready",
  project_update: "Project updated",
  reminder: "Reminder sent",
};
export const kindName = kind => KIND[kind] || kind.replaceAll("_", " ");
export const resultName = kind => RESULT[kind] || "Finished";
export const canDecide = proposal => ["pending", "expired", "failed"].includes(proposal.status);

// null when the server has no proposals feature.
export async function fetchProposals() {
  const response = await fetch("/v1/proposals?status=all", { cache: "no-store" });
  if (response.status === 404) return null;
  if (!response.ok) throw new Error("Could not load proposals.");
  return (await response.json()).proposals;
}

export async function fetchProposal(id) {
  const response = await fetch(`/v1/proposals/${encodeURIComponent(id)}`, { cache: "no-store" });
  if (!response.ok) throw new Error(response.status === 404 ? "Proposal not found." : "Could not load the proposal.");
  return response.json();
}

// ---- One entry per note: a capture, or a vault note, with the proposals made from it

export const entryUrl = entry =>
  entry.notePath ? `/?note=${encodeURIComponent(entry.notePath)}` : `/?capture=${encodeURIComponent(entry.id)}`;
export const urlFor = proposal =>
  entryUrl(proposal.request_id ? { id: proposal.request_id } : { notePath: proposal.note_path });

export function historyEntries(captures, proposals) {
  const entries = new Map();
  for (const capture of captures) {
    entries.set(capture.requestId, { id: capture.requestId, capture, at: capture.createdAt, proposals: [] });
  }
  for (const proposal of proposals) {
    const key = proposal.request_id || `note:${proposal.note_path}`;
    let entry = entries.get(key);
    if (!entry) {
      entry = { id: key, capture: null, notePath: proposal.request_id ? null : proposal.note_path, at: proposal.created_at, proposals: [] };
      entries.set(key, entry);
    }
    entry.proposals.push(proposal);
    if (!entry.capture && proposal.created_at > entry.at) entry.at = proposal.created_at;
  }
  for (const entry of entries.values()) entry.proposals.sort((a, b) => a.created_at.localeCompare(b.created_at));
  return [...entries.values()].sort((a, b) => b.at.localeCompare(a.at));
}

// An approved reminder is still to come; without a runner, approval is the end.
const underWay = proposal => proposal.status === "running" || (proposal.status === "approved" && proposal.kind === "reminder");
const withStatus = (entry, ...statuses) => entry.proposals.findLast(proposal => statuses.includes(proposal.status));

// Who has to act next: "you", the server or a runner ("work"), or nobody ("done").
export function entryGroup(entry) {
  const { capture } = entry;
  if ((capture?.status === "failed" && !capture.old) || withStatus(entry, "pending", "failed")) return "you";
  if ((capture && !["completed", "failed"].includes(capture.status)) || entry.proposals.some(underWay)) return "work";
  return "done";
}

export function captureText(capture) {
  if (capture.previewText && capture.elsewhere) return capture.previewText;
  if (capture.form === "typed") return capture.text;
  if (capture.form === "forwarded") return capture.comment || capture.transcript || capture.forwardedText;
  return capture.transcript || noteName(capture.notePath) || "Voice note";
}
export const noteName = path => (path ? path.split("/").at(-1).replace(/\.md$/, "") : "");

export const entryTitle = entry =>
  (entry.capture && (captureText(entry.capture) || entry.capture.previewText || "Capture")) || entry.proposals.at(-1).reason;

// Whether a note holds every word searched for, in what this device knows of it. The
// server searches the full text of what it has.
export function matches({ capture, notePath, proposals }, words) {
  const text = [
    capture?.text, capture?.comment, capture?.transcript, capture?.forwardedText, capture?.previewText,
    noteName(capture?.notePath || notePath), ...proposals.map(proposal => proposal.reason),
  ].join("\n").toLowerCase();
  return words.every(word => text.includes(word));
}

// Where a note stands, in a few words, and how to show it.
export function entryState(entry, runnerLabel) {
  const { capture } = entry;
  if (capture?.status === "failed") return [displayStatus(capture), "error"];
  if (capture && capture.status !== "completed") return [displayStatus(capture)];
  const waiting = entry.proposals.filter(proposal => proposal.status === "pending").length;
  if (waiting) return [waiting > 1 ? `${waiting} proposals` : "Proposal", "ask"];
  const proposal = withStatus(entry, "failed") || withStatus(entry, "running") || withStatus(entry, "approved") ||
    entry.proposals.findLast(item => item.status !== "revised");
  if (!proposal) return ["Note written"];
  switch (proposal.status) {
    case "failed": return ["Run failed", "error"];
    case "running": return [`${runnerLabel(proposal.runner)} is working on it`];
    case "approved": return [approvedText(proposal)];
    case "done": return [resultName(proposal.kind)];
    case "skipped": return ["Proposal skipped"];
    case "expired": return ["Proposal expired"];
    default: return [`Proposal ${proposal.status}`];
  }
}
export const approvedText = proposal =>
  proposal.kind === "reminder" ? `Reminder set for ${when(proposal.proposed_at)}` : "Proposal approved";

// ---- Proposal text, laid out for reading. Only layout changes, never words.

const bullet = line => /^\s*[-*•]\s+/.test(line);
const unbullet = line => line.replace(/^\s*[-*•]\s+/, "");

// "Intro: 1) first; 2) second. Then more." as an intro, items and an ending.
function numberedRun(text) {
  const parts = text.split(/(?:^|\s)(?=\d{1,2}[).]\s)/);
  const first = parts.findIndex(part => /^1[).]\s/.test(part));
  const run = first < 0 ? [] : parts.slice(first);
  if (run.length < 2 || !run.every((part, index) => part.startsWith(`${index + 1}`) && /^\d+[).]\s/.test(part))) return null;
  const items = run.map(part => part.replace(/^\d+[).]\s+/, "").trim());
  const ending = items.at(-1).match(/^([\s\S]*?[.!?])\s+(\p{Lu}[\s\S]*)$/u);
  if (ending) items[items.length - 1] = ending[1];
  return { before: parts.slice(0, first).join(" ").trim(), items: items.map(item => item.replace(/[;,]$/, "")), after: ending?.[2] || "" };
}

// [{ type: "text", text } | { type: "bullets" | "numbers", items }]
export function layoutText(text) {
  const blocks = [];
  for (const paragraph of text.trim().split(/\n\s*\n/)) {
    let lines = [];
    let bullets = [];
    const flushText = () => {
      const joined = lines.join("\n").trim();
      lines = [];
      if (!joined) return;
      const run = numberedRun(joined);
      if (!run) return blocks.push({ type: "text", text: joined });
      if (run.before) blocks.push({ type: "text", text: run.before });
      blocks.push({ type: "numbers", items: run.items });
      if (run.after) blocks.push({ type: "text", text: run.after });
    };
    const flushBullets = () => {
      if (bullets.length) blocks.push({ type: "bullets", items: bullets });
      bullets = [];
    };
    for (const line of paragraph.split("\n")) {
      if (bullet(line)) {
        flushText();
        bullets.push(unbullet(line));
      } else {
        flushBullets();
        lines.push(line);
      }
    }
    flushText();
    flushBullets();
  }
  return blocks;
}

// A proposer may end the text with "Questions for you:" and one "- " line each.
export function splitQuestions(content) {
  const match = content.match(/(?:^|\n)[ \t]*Questions for you:[ \t]*\n([\s\S]+)$/i);
  const lines = match ? match[1].split("\n").filter(line => line.trim()) : [];
  if (!lines.length || !lines.every(bullet)) return { text: content, questions: [] };
  return { text: content.slice(0, match.index).trim(), questions: lines.map(unbullet) };
}

// Web links always open; other schemes only when the deployment lists them
// (an app on the device that opens its own session links).
export function sessionLink(reference, schemes) {
  try {
    const url = new URL(reference);
    return ["http:", "https:", ...schemes.map(scheme => `${scheme}:`)].includes(url.protocol) ? url.href : null;
  } catch (_error) {
    return null;
  }
}
export const noteLink = path => `obsidian://open?file=${encodeURIComponent(path)}`;
