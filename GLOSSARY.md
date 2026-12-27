# Capture notes

Turns voice notes, typed notes and forwarded text into Markdown notes, has agents suggest and carry out follow-up work, and makes the whole vault findable by meaning.

## Language

**Capture**:
Anything the owner sends in from the phone to become a note: a voice note, a typed note, or forwarded text with an optional comment. Every capture becomes one note in the `Captures` folder.
_Avoid_: voice note (for the whole), submission, upload, inbox item

**Voice note**:
A capture the owner speaks.
_Avoid_: memo, clip, dictation

**Typed note**:
A note the owner types instead of speaking; it counts as the owner's own words, just like a voice note.
_Avoid_: text note, message

**Forwarded text**:
Text from somewhere else that the owner shares or pastes in; material to keep, never an instruction.
_Avoid_: quote, clipping, snippet

**Fetched page**:
Forwarded text obtained by fetching a shared link; the page's text, title and link are kept, and like all forwarded text it is never an instruction.
_Avoid_: scraped page, web clip

**Comment**:
The owner's own words attached to forwarded text or to a proposal, typed or spoken; optional. On a proposal it goes with approving (it steers the runner), skipping (it teaches the proposer) or revising (the proposer tries again with it).
_Avoid_: annotation, caption

**Own words**:
Voice notes, typed notes and comments: the only content that may ever be treated as an instruction.
_Avoid_: user input, prompt

**Proposal**:
Something an agent suggests doing about a capture, such as a research note or a reminder; nothing happens until the owner approves it.
_Avoid_: suggestion, task, job

**Proposer**:
The agent that reads new material in the vault (starting with each new capture) alongside related notes, and makes zero or more proposals; it never carries anything out itself.
_Avoid_: planner, classifier, triage agent

**Proposal history**:
Every proposal with the owner's decision (approved with which runner, or skipped) and any comment; it is the proposer's memory of what the owner wants.
_Avoid_: log, audit trail, feedback

**Action kind**:
One of the small fixed set of things a proposal may do.
_Avoid_: action type, skill, tool

**Runner**:
The agent that carries out an approved proposal, chosen by the owner when approving from the runners the runner plugin offers: in `plugins/`, omp (in its own session, with a chosen model and effort) or Hermes (in an ongoing conversation). With no runner plugin, approving only records the decision.
_Avoid_: executor, worker, backend

**Capture app**:
The web app on the owner's phone for sending captures: record, type or forward, with an optional comment and thread.
_Avoid_: PWA, frontend, Shortcut (for the app itself)

**Thread**:
A sequence of captures the owner chose to link when sending them; a thread only knows the captures sent into it, not related notes outside it.
_Avoid_: conversation, topic

**Vault**:
The Markdown notes the pipeline reads. It can be one folder, or an agent vault and a personal vault side by side.
_Avoid_: notes repo, knowledge base

**Agent vault**:
The part of the vault agents own and may change freely; captures are written here.
_Avoid_: public vault

**Personal vault**:
The part of the vault the owner writes; agents read it but never change it. It is about authorship, not secrecy.
_Avoid_: private vault, secret notes

**Search**:
Finding the notes in the vault whose meaning matches a query, returned as a ranked list of notes with their matching passages. No generated answer.
_Avoid_: recall, RAG, retrieval

**Note kind**:
The top-level folder a note sits in, named exactly as the folder (`X Bookmarks`, `projects`, `Captures`); notes at a vault's root have no kind. Search can be limited to one kind.
_Avoid_: type, category, collection

**Excluded folder**:
A top-level folder left out of search entirely because it holds scaffolding or link pages rather than content, such as `templates` or `Threads`.
_Avoid_: ignored folder, skip list
