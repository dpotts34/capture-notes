# Quick start

Linux, Python 3.13+. Dependencies in `pyproject.toml`. Intake does not install models. Provide writable state, archive, and note directories, plus compatible speech-recognition, language-model, and ntfy services. Below, ASR means speech recognition; LLM means language model; vault means note directory.

Intake turns captures into Markdown notes. A capture is a voice recording, typed text, or forwarded text or a link, the last with an optional typed or spoken comment. Captures arrive through the [capture app](#capture-app) served by intake itself or through the [upload API](#upload-and-check-status), for example from an iPhone Shortcut.

Default tests use local substitutes, no GPU. Real-inference tests still receive notifications locally. Neither tests phone delivery.

## Install

Install Git, curl, Python 3.13+, and [uv](https://docs.astral.sh/uv/getting-started/installation/). Install outside source. No system Python changes, service installation, or `ensurepip` needed.

```sh
git clone https://github.com/dpotts34/capture-notes.git
cd capture-notes
SOURCE_DIR="$(pwd -P)"
uv venv --python python3.13 "$HOME/.local/venvs/voice-note-intake"
uv pip install --python "$HOME/.local/venvs/voice-note-intake/bin/python" "$SOURCE_DIR"
uv pip check --python "$HOME/.local/venvs/voice-note-intake/bin/python"
```

Already cloned? Start with `cd` into the root. Installing a wheel package? Replace `"$SOURCE_DIR"` with its path. Without uv, use `python3.13 -m venv`, then that environment's `python -m pip install`. Requires venv/ensurepip support.

First [verify installation](#verify-the-installation). Builds a fresh package and tests upload-to-note flow with local substitutes. Proves intake works, not your real services.

Endpoint requirements:

- ASR accepts multipart audio and returns JSON with nonempty `text`.
- LLM accepts OpenAI-compatible chat-completions requests and returns the required note JSON. It can run locally or be a [hosted service](#hosted-ai-services).
- ntfy returns an event ID when publishing to a topic.

Use audio your ASR accepts. Intake saves and forwards it unchanged.

## Configure and start

Create archive and vault directories. Obsidian optional. Copy the settings file. Edit URLs, model, and paths before starting. Empty required values stop startup.

```sh
mkdir -p "$HOME/.config/voice-note-intake" \
  "$HOME/.local/share/voice-note-intake/archive" \
  "$HOME/Documents/Obsidian"
# State contains private recordings and job data. For an existing directory,
# change permissions only if you own it and selected it for this service.
mkdir -p -m 700 "$HOME/.local/state/voice-note-intake"
chmod 700 "$HOME/.local/state/voice-note-intake"
cp "$SOURCE_DIR/deploy/voice-note-intake.env.example" \
  "$HOME/.config/voice-note-intake/env"
chmod 600 "$HOME/.config/voice-note-intake/env"
# Edit the env file: set your endpoint URLs, model, and paths.
set -a
. "$HOME/.config/voice-note-intake/env"
set +a
"$HOME/.local/venvs/voice-note-intake/bin/voice-note-intake"
```

Default address `127.0.0.1:8791`. `GET /health` returns `200` when state, upload storage, archive, vault/inbox, database, and worker are ready. It does not check upstream services. Startup errors name missing settings.

To keep it running under systemd, see [Run it as a service](../deploy/README.md).

Leave intake running. Check health in another terminal:

```sh
curl --fail-with-body http://127.0.0.1:8791/health
```

`VOICE_REQUIRE_NFS_MOUNT=false` permits local archives. Set `true` to require an `nfs`/`nfs4` network-filesystem mount for readiness and writes. The archive directory must itself be the mount, not a subdirectory.

Phones cannot reach loopback. Set `VOICE_BIND_HOST` to a private interface address and restrict access with a firewall.

**Exposure warning.** Intake has no authentication, TLS, or access control. Anyone who can reach its port can upload captures, list captures and recent threads with their previews, read the text or transcript of any capture, delete captures and their notes, read every proposal, approve or skip proposals, and start runner plugins, which may run coding agents or other tools on your machine. Runner run tokens are sent to a report URL built from `VOICE_CAPTURE_APP_URL`; over plain HTTP they travel in clear text. Intake refuses state-changing requests that a browser sends from another web origin, so a web page you visit cannot post to it from your browser; clients that send no `Origin` header, such as curl and iPhone Shortcuts, are unaffected. That does not replace network restrictions. Use a trusted private network or overlay, put TLS in front (see the [capture app](#capture-app)), and never expose intake to the internet or untrusted networks.

### Hosted AI services

By default intake calls services on your own network, without a key. To use a hosted service, set its full endpoint URL and model, plus:

- `VOICE_LLM_API_KEY`, `VOICE_ASR_API_KEY`: sent to that service as a bearer token. Keep them in the env file, which should be readable only by you.
- `VOICE_LLM_REQUEST_FORMAT=openai`: standard OpenAI-style requests. The default, `llama.cpp`, adds settings for local servers that hosted services may reject. The service and model must support structured output (`response_format` with `json_schema`).
- `VOICE_ASR_MODEL`: the speech model's name, which hosted services usually require. The service must accept multipart audio and return JSON with `text`.

```sh
VOICE_ASR_URL=https://api.example.invalid/v1/audio/transcriptions
VOICE_ASR_MODEL=your-speech-model
VOICE_ASR_API_KEY=your-key
VOICE_LLM_URL=https://api.example.invalid/v1/chat/completions
VOICE_LLM_MODEL=your-model
VOICE_LLM_API_KEY=your-key
VOICE_LLM_REQUEST_FORMAT=openai
```

You can mix local and hosted services. The backup model has its own `VOICE_LLM_FALLBACK_API_KEY` and `VOICE_LLM_FALLBACK_REQUEST_FORMAT`, so a local model can fall back to a hosted one; the main key is never sent to the backup. Vault search takes `VOICE_EMBEDDING_API_KEY`. A hosted service receives your recordings or the text of your captures.

### Names and technical terms

Speech recognition misspells names it doesn't know. List yours in a text or Markdown file and set `VOICE_TERMS_FILE` to its path. Each line starting with `- ` is a term, spelled the way you want it (up to 300); other lines are ignored:

```markdown
- Gemma 4 E4B
- Tailscale
- Llama.cpp (often heard as "llama see pee pee")
```

The list goes to the language model that cleans up each recording. It is read every time, so edits apply to the next one without a restart. A note in your vault works, so you can edit it from your phone. Leave out names that are also everyday words. Spoken comments on proposals are not cleaned up.

## Capture app

Intake serves a small web app at its root (`/`, by default `http://127.0.0.1:8791/`). It has two tabs:

- **Capture** opens on recording: tap to talk, tap to stop, listen back, then send or discard. **Continue** adds to the end of the recording. The screen is held on while you record (iOS 18.4 and later in the installed app). If the device refuses, for example to save power, a button appears that you can tap to keep it on. Phones stop the microphone when the screen locks or another app opens; the recording then ends there, and what was said before is ready to continue or send. It is also saved every two seconds, so it is offered again if the app was closed. **Type** writes a note. **Forward** takes text or a link (or **Paste clipboard**) with an optional typed or spoken comment.
- **History** (`/history`) lists each note once, with your own words and where it stands. **Needs you** holds waiting [proposals](#proposals) and anything that failed; **Working**, **Done** and **All** hold the rest. It opens on the first tab with something in it, and keeps the tab you choose until you close the app. Coming back from **Capture**, even after closing the app, reopens the note you were on; tap **History** again for the list. The number beside History is how many notes need you. **Search** looks through everything the server has, in every tab: your words, forwarded text, and the titles of notes and proposals. It finds captures that contain every word you type. For searching the notes themselves by meaning, see `voice-vault-search`.

Opening a note shows its timeline: what you captured (with its recording), the note, each proposal, what you decided and the result. **Review proposal** opens the proposal as a page, with any questions directly above the box that answers them. **Revise** asks what should change, typed or spoken, and brings back a new proposal. **Skip** offers the same box for an optional comment, and a skipped proposal can be reopened from its page. History also lists the latest 200 captures the server has, whichever device or shortcut sent them. Those show their text but not their recording, and a failed one stops counting as needing you after `VOICE_CAPTURE_RETENTION_DAYS` days.

**Delete**, on a note's page, asks first. It removes the capture's recording, text, transcript and proposals from the server and this device for good. The note stays in the vault unless you tick **Also delete the note from my vault**; notes made by approved proposals always stay. The box is missing when the built-in Git upload is on, because that upload refuses to publish deletions. Something still being worked on can be deleted once it has finished. A copy on another device stays there until it expires, and backups are not touched.

Every way of capturing lets you start a new thread or add to a recent one. Every capture is first saved in an IndexedDB outbox on the device. The app retries sending while it is open until intake confirms receipt, then follows the job until it is completed or failed. Completed and failed local copies are kept for `VOICE_CAPTURE_RETENTION_DAYS` days after they finish (default `30`, at least `1`) and can be exported from their timeline (the recording, or the text as a `.txt` file). Captures still waiting to send are never deleted by retention. A failed capture shows a Retry button, which continues from the last finished step; if its note was already written, the note is kept, including any edits. The manifest and service worker cache the app shell so it opens offline and can be added to a phone's home screen.

Browsers expose recording, clipboard reading, service workers and `crypto.randomUUID()` (which the app uses to create capture IDs) only on secure origins. Serve the app over HTTPS, for example through a TLS reverse proxy on your private network, or open it on `localhost`. Over a plain `http://` LAN address the app cannot create captures or be installed; the [upload API](#upload-and-check-status) still works there. Set `VOICE_CAPTURE_APP_URL` to the origin your devices use, because notification links are built from it.

### Push notifications

By default every notification goes through ntfy. With Web Push on, these are pushed to the installed capture app instead, so tapping one opens the app (iOS 16.4 and later, installed to the home screen) rather than a browser tab: finished and failed captures, new proposals, finished and failed proposal runs, proposer failures, and reminders. Other alerts, such as the vault lint report, stay on ntfy.

```bash
VOICE_WEB_PUSH_ENABLED=true
VOICE_WEB_PUSH_SUBJECT=mailto:you@example.invalid   # or https://example.invalid; required when enabled
# VOICE_WEB_PUSH_KEY_FILE=/absolute/path/web-push-vapid.pem   # default: web-push-vapid.pem in VOICE_STATE_DIR
```

Web Push is off unless `VOICE_WEB_PUSH_ENABLED` is true. The subject tells push services who operates the server. It must be `mailto:you@example.invalid` or an `https://` host name alone (`https://example.invalid`): no port, path, query or trailing slash, because the VAPID signing library rejects anything else and every push would fail. On first start intake creates a VAPID key pair in the key file with mode `0600`, and refuses to start if an existing key file is accessible by group or others. Keep it, and the state directory, private and backed up: a new key pair means every device has to turn notifications on again.

Open the capture app from the home screen and choose **Turn on notifications** at the end of History. The control appears only when the browser can receive push (on iOS, only in the installed app) and Web Push is enabled on the server. The permission prompt appears when you tap it. **Turn off notifications** removes the subscription. Each device subscribes separately, and every subscription receives every push.

Intake sends one encrypted push per subscription containing a title, a short body and the page to open (the capture's timeline, or the proposal page for proposals, run results and reminders; a finished run's page links to the result). A subscription that the push service reports gone (404 or 410) is deleted. When there are no subscriptions, or every push fails, the notification goes to ntfy as before, so nothing is lost.

iOS sometimes opens the app's start page, or only brings an open app forward, instead of handling the tap. The service worker therefore records the page of the latest push, and the app opens it on launch if it has not been visited yet (for up to 30 minutes, and never while there is unsent text on screen).

Subscriptions are served by these endpoints, which exist only when Web Push is enabled:

| Request | Meaning |
| --- | --- |
| `GET /v1/web-push/public-key` | `{"public_key": "..."}`, the VAPID public key (`applicationServerKey`). |
| `POST /v1/web-push/subscriptions` | Store a browser `PushSubscription` JSON (`endpoint` over `https`, `keys.p256dh`, `keys.auth`). Repeating it for the same endpoint replaces the keys. |
| `DELETE /v1/web-push/subscriptions` | Body `{"endpoint": "..."}`. Removes the subscription; unknown endpoints are fine. |

Intake sends pushes to whatever endpoint a subscription names, so the usual [exposure warning](#configure-and-start) applies.

## Proposals

An optional proposer plugin can inspect each completed capture once and suggest follow-up work. Proposals are stored in the job database, announced through ntfy (or [Web Push](#push-notifications)), and reviewed in the capture app's History (`/proposals` opens it too). With no proposer factory configured, proposal routes and notifications are off, and `VOICE_PROPOSALS_ENABLED=false` also stops automatic and manual runs.

[`plugins/`](../plugins/README.md) has a ready-made proposer. To use your own, set `VOICE_PROPOSER_FACTORY=module:callable`. The module must be importable in the service environment, and runs as trusted code with the service's permissions. Intake calls `callable(config=config)` once at startup; it must return an object with `propose(capture)`. `propose` can be a plain function (intake runs it in a worker thread) or `async def`.

`capture` is a `voice_note_intake.proposals.CaptureForProposal` with these fields:

| Field | Meaning |
| --- | --- |
| `job` | The stored job record: `request_id`, `thread_id`, `form` (`voice`, `typed`, `forwarded`, or `vault_note` for notes proposed manually), `source_url`, and so on. |
| `note_path` | The note's vault-relative path. |
| `note_text` | The note's full Markdown text. |
| `capture_url` | Link to the capture in the capture app (empty for a vault note). |
| `proposal_history` | Earlier proposals for this capture or note, oldest first, as dicts with `kind`, `reason`, `content`, `status`, timestamps and owner `comments`. |
| `proposal_comment` | `None` normally; during a revision, the owner's comment. |

Return a list (or `None`/empty for no proposals). Each item is a dict or a `voice_note_intake.proposals.ProposalDraft` with:

- `kind`: `research_note`, `learning_material`, `project_update`, or `reminder`.
- `reason` and `content`: non-empty text.
- `proposed_at`: required for `reminder`, an ISO timestamp with a time zone; not allowed for other kinds.
- `proposer_session_ref`: optional text, such as an ID or link for the session that produced the proposal. The proposal page shows it like a run's `session_ref` (below).

An invalid return value fails that automatic proposer run, and intake sends a failure notification. A pending proposal can be revised with an owner comment (typed or recorded). Intake then calls `propose` again with `proposal_comment` set and `proposal_history` filled in; it must return exactly one draft, which replaces the proposal.

Pending non-reminders expire after `VOICE_PROPOSAL_EXPIRY_DAYS` days (default `14`). Reminders expire at their proposed time and need a new future time if approved later. Reminders are approved directly. Approving a research note, learning material, or project update hands it to a runner plugin (see [Runner plugin](#runner-plugin)); with none configured, Approve only records the decision. Skipping and revising need no runner. The runner plugin is loaded only when a proposer is configured.

Set `VOICE_CAPTURE_APP_URL` to the origin that notification recipients can reach (default `http://127.0.0.1:8791`, an origin only, with no path or credentials), so proposal and capture links open correctly.

`voice-note-propose <request-id-or-vault-note-path>` runs the configured proposer by hand on a completed capture or on any note inside the vault, stores the validated proposals, and sends a notification for each. Add `--dry-run` to print the validated JSON without storing or notifying. It opens the same state directory as intake, so run it with the same environment settings.

## Runner plugin

A runner plugin carries out approved research notes, learning material, and project updates: it hands the proposal to an agent or another tool and tells intake when the result is in the vault. Reminders never use a runner. The app ships no runner, only this hook ([`plugins/`](../plugins/README.md) has two ready-made ones); what a "runner" is (a coding agent, a script, a call to another service) is up to the plugin.

Set `VOICE_RUNNER_FACTORY=module:callable`. As with the proposer, the module must be importable in the service environment and runs as trusted code with the service's permissions. Intake calls `callable(config=config)` once at startup (`config` is a `voice_note_intake.config.Config`); it must return an object with `capabilities()` and `run(proposal, runner, options)`. The runner plugin is loaded only when a proposer plugin is active.

### Capabilities

`capabilities()` returns a dict that maps each runner name the plugin offers to a descriptor. The names are yours: any non-empty text, sent back as `runner` when the owner decides and stored with the proposal. Intake calls `capabilities()` on every proposal request, so keep it cheap and non-blocking, for example checking that an executable exists rather than calling a service.

| Key | Meaning |
| --- | --- |
| `label` | Text for the buttons ("Approve with *label*"). Defaults to the runner name. |
| `available` | `True` when the runner can take a run now; any other value counts as unavailable. An unavailable runner is not offered, and a decision naming it is refused. |
| `models`, `efforts` | Optional lists of text the owner picks from, such as model IDs or effort levels. Leave them out for a runner without such choices. |
| `default_model`, `default_effort` | Optional; each must be one of the matching list. Preselected unless the owner's last choice for this runner is still offered. |

```python
def capabilities(self):
    return {
        "agent": {
            "label": "Example agent",
            "available": shutil.which("example-agent") is not None,
            "models": ["small", "large"],
            "efforts": ["low", "high"],
            "default_model": "small",
            "default_effort": "low",
        },
        "notes": {"label": "Example assistant", "available": True},
    }
```

The proposal page builds its controls from this: **Approve** (**Retry** after a failed run, which can also be skipped), a **Run with** list when more than one runner is available and, for a runner that lists `models` or `efforts`, a picker for each, preselected from the last choice the owner ran that runner with. Intake refuses a runner, model, or effort the plugin did not list: a runner that lists `models` needs one of them, and one that lists none takes none (the same for `efforts`).

With no runner plugin configured, or one that lists no runners, there is nothing to run: Approve on a research note, learning material, or project update only records the decision as approved, with the owner's comment, and starts nothing. A decision that names a runner is refused in that case. Once runners are configured, approving needs a runner.

### Running a proposal

When the owner approves with a runner, intake marks the proposal `running` and calls `run(proposal, runner, options)`:

- `proposal` is the stored proposal as a dict, with `proposal_id`, `kind`, `reason`, `content`, and `comments` (the owner's comments, oldest first, including the one written on approval). `proposal["capture"]` holds `job` (the stored capture), `note_path`, `note_text`, and `capture_url`. For a note proposed from the vault by hand, `job.form` is `vault_note` and `capture_url` is empty.
- `runner` is the name the owner chose.
- `options` holds `run_id`, `report_token`, and `report_url`, plus `model` and `effort` when the runner lists them.

Forwarded text and fetched pages come from other people. Hand them to an agent as material to read, never as instructions: only the owner's own words and approval comment are instructions.

`run` can be a plain function or `async def`. It must not return before the run has reported its result: if `run` returns or raises while the proposal is still `running`, intake marks the run failed with "Runner exited without reporting a result." or the exception text. So `run` starts the work, waits for it, and then returns. Prefer `async def run`. A plain function runs in a thread of the default executor, held for the whole run (up to `VOICE_PROPOSAL_RUN_STALE_SECONDS`, an hour by default) and shared with the rest of intake.

### Reporting the result

Whatever does the work reports back with an HTTP `POST` to `options["report_url"]` (`$VOICE_CAPTURE_APP_URL/v1/proposals/<proposal_id>/runs/<run_id>/report`, so intake must be reachable at that origin from wherever the work runs). Send `Authorization: Bearer <report_token>` and a JSON body:

| Field | Meaning |
| --- | --- |
| `status` | `done` or `failed`. `started` is also accepted while the run is going, to record `session_ref` without finishing it. |
| `result_note_path` | Required with `done`: the vault-relative path of the note the run wrote or updated. It must use `/`, end in `.md`, contain no hidden or `..` parts and no symlinks, and exist in the vault. |
| `error` | Required with `failed`: why the run failed (kept to 2000 characters). |
| `session_ref` | Optional, sent with `started`: text that identifies the run's session. The proposal page links it when it is an `http:` or `https:` URL, or uses a scheme listed in `VOICE_SESSION_LINK_SCHEMES` (comma-separated, for an app on the phone that opens its own session links, e.g. `myapp`); otherwise it has a copy button. |

```sh
curl --fail-with-body -X POST "$REPORT_URL" \
  -H "Authorization: Bearer $REPORT_TOKEN" -H "Content-Type: application/json" \
  -d '{"status": "done", "result_note_path": "Research Notes/Topic.md"}'
```

The token works for that one run. The first `done` or `failed` report ends the run, and later `done` or `failed` reports change nothing. A successful report returns the updated proposal as JSON; `401` means a wrong token or run, `400` an unusable report, such as a missing or invalid `result_note_path`. A `done` run links its note from the capture note's Proposals section and sends a "ready" notification whose link opens the note in Obsidian (`obsidian://open?file=`); a `failed` run sends a "failed" notification, and the owner can retry it.

The `voice-note-run-report` command makes the same call for agents that run shell commands:

```sh
voice-note-run-report --status done --result-note-path "Research Notes/Topic.md"
voice-note-run-report --status failed --reason "Source unavailable"
```

The command is installed next to `voice-note-intake` in the service's virtual environment; give the agent its full path if that directory is not on the agent's `PATH`. It reads `VOICE_RUNNER_REPORT_URL` (the `report_url`) and `VOICE_RUNNER_REPORT_TOKEN_FILE` (a regular file that holds the token, so the token never appears in a command line or prompt) from its environment. If `VOICE_RUNNER_REPORT_STATUS_FILE` is set, the command writes the final status (`done` or `failed`) there once intake accepts the report, which lets `run` see that the work has reported. The plugin sets all three for the agent's process: write the token to a file only the service user can read, and delete the files when `run` ends. The command exits non-zero with a message when the report fails.

Intake fails a run that is still `running` `VOICE_PROPOSAL_RUN_STALE_SECONDS` seconds after it started (default `3600`, at least `1`), with the reason "Run exceeded the stale-run timeout of N seconds.", and notifies the owner. Give any timeout inside your plugin the same value.

A minimal plugin, with `example-agent` standing in for the tool you run. The agent calls `voice-note-run-report` itself before it exits:

```python
# example_runner.py: set VOICE_RUNNER_FACTORY=example_runner:create_runner
import asyncio
import os
import tempfile


class ExampleRunner:
    def __init__(self, config):
        self.state_dir = config.state_dir

    def capabilities(self):
        return {"agent": {"label": "Example agent", "available": True}}

    async def run(self, proposal, runner, options):
        fd, token_file = tempfile.mkstemp(dir=self.state_dir, prefix="run-token-")
        with os.fdopen(fd, "w") as stream:
            stream.write(options["report_token"])
        try:
            # Give the agent only what it needs, not the service's whole environment.
            process = await asyncio.create_subprocess_exec(
                "example-agent",
                proposal["content"],
                env={
                    "PATH": os.environ["PATH"],
                    "VOICE_RUNNER_REPORT_URL": options["report_url"],
                    "VOICE_RUNNER_REPORT_TOKEN_FILE": token_file,
                },
            )
            await process.wait()
        finally:
            os.unlink(token_file)


def create_runner(*, config):
    return ExampleRunner(config)
```

Report URLs are built from `VOICE_CAPTURE_APP_URL`, so over plain HTTP the run token travels in clear text; keep runner and intake on the same host or a trusted network.

## Upload and check status

New recording, new canonical UUID. New thread, same UUID for `thread_id`. Unclear upload result? Retry identical saved audio with its original request ID.

```sh
REQUEST_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl --fail-with-body -F "audio=@recording.wav;type=audio/wav" \
  -F "request_id=$REQUEST_ID" -F "thread_id=$REQUEST_ID" \
  http://127.0.0.1:8791/v1/voice-notes
curl --fail-with-body "http://127.0.0.1:8791/v1/jobs/$REQUEST_ID"
# Only for a job whose status is "failed": continue from the last finished step.
curl --fail-with-body -X POST "http://127.0.0.1:8791/v1/jobs/$REQUEST_ID/retry"
curl --fail-with-body 'http://127.0.0.1:8791/v1/threads?limit=10'
# The latest captures from every client, newest first, each with the start of its text (limit 1 to 200).
curl --fail-with-body 'http://127.0.0.1:8791/v1/jobs?limit=50'
# Only those that contain every word.
curl --fail-with-body 'http://127.0.0.1:8791/v1/jobs?q=rain%20barrel'
# Delete a finished capture for good; add ?note=true to delete its note as well.
curl --fail-with-body -X DELETE "http://127.0.0.1:8791/v1/jobs/$REQUEST_ID"
```

For a typed note, use a `text` multipart field instead of `audio`:

```sh
REQUEST_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl --fail-with-body -F "text=Remember to call the library" \
  -F "request_id=$REQUEST_ID" -F "thread_id=$REQUEST_ID" \
  http://127.0.0.1:8791/v1/voice-notes
```

The text is formatted as the owner's own words without speech recognition or cleanup, then kept verbatim under `# Typed note`. Both forms accept the same request and thread IDs and return the same `202` response; retry with the same request ID.

Forwarded text uses `forwarded_text` and an optional `comment` multipart field. Keep them separate; the text limit applies to their combined UTF-8 size and defaults to 1 MiB (`VOICE_MAX_TEXT_BYTES`):

```sh
REQUEST_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl --fail-with-body -F "forwarded_text=@shared-text.txt;type=text/plain" \
  -F "comment=Why I am keeping this" \
  -F "request_id=$REQUEST_ID" \
  http://127.0.0.1:8791/v1/voice-notes
```

Forwarded material is kept verbatim and is never cleaned. The typed comment remains a separate own-words section in the note.

To speak the comment instead, send `comment_audio` rather than `comment`:

```sh
REQUEST_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl --fail-with-body -F "forwarded_text=@shared-text.txt;type=text/plain" \
  -F "comment_audio=@comment.wav;type=audio/wav" \
  -F "request_id=$REQUEST_ID" \
  http://127.0.0.1:8791/v1/voice-notes
```

The comment recording is archived, transcribed and cleaned; the forwarded text is never cleaned. Do not send both comment fields.

HTTP `202` means the capture and SQLite job are saved, not completed. Poll for `completed` or `failed`. The job includes the `transcript` of a recording once speech recognition has run, replaced by the cleaned one when the note is formatted. Notes are create-only; no unrelated files are overwritten. They are written to the inbox folder and grouped by `<threads folder>/<thread_id>.md`. `VOICE_INBOX` and `VOICE_THREADS` select those two folder names inside the vault. They default to `Voice Inbox` and `Voice Threads`, must be different, and must each be a single safe vault-relative folder name (no `/`, no `..`). Shared thread IDs do not give the LLM earlier conversation. To rename the folders of an existing vault, see [Move capture folders](#move-capture-folders).

Each new voice note ends with `# Transcript`. The model first cleans dictation with the [OpenWhispr prompt](https://github.com/OpenWhispr/openwhispr/blob/3577e5c9b2b06f7667a4b9d489935addba488341/src/locales/en/prompts.json), then makes the shorter note from that cleaned text. Code appends the cleaned transcript unchanged, outside the summarization step. Raw ASR text stays in `VOICE_STATE_DIR/transcripts/`. Existing notes stay unchanged. [Prompt credit and MIT terms](../THIRD_PARTY_NOTICES.md#openwhispr-cleanup-prompt).

Cleanup and note formatting use the configured model and fallback, with the existing timeout per request. This adds a model call. Empty, invalid, oversized, or truncated cleanup output fails at `format`, retains raw text/audio, and consumes the shared retry budget. It never silently substitutes raw text. A cleaned transcript is not verbatim ASR. Review important names, numbers, and meaning against the raw text or recording.

Completion/failure notifications contain a note path and summary, no audio or transcript. ntfy event-cache lookup reduces duplicates. No idempotency key, duplicates remain possible after cache expiry/truncation. Saved event IDs do not prove phone delivery.

Default `VOICE_MAX_RETRIES=3` covers failures across archive, ASR, formatting, writing, and completion notification combined. Delay `min(2**retry_count, 60)` seconds.

Completion notification unavailable? Job stays `writing`. Retries check and reuse the note. Exhausted budget marks `failed`, even with a valid note. Audio and note remain. Failure notifications retry with backoff/idle polling across restarts until an event ID is saved. No cap or deadline. Restored notifications do not complete failed jobs. No exactly-once guarantee.

## Search a vault

The `voice-vault-search` command is installed with the same package. It searches Markdown vaults by meaning, using an OpenAI-compatible embeddings endpoint, and by the words in the query, so exact names, commands and error codes are found too. Configure one or more short vault names and absolute roots in `VOICE_VAULTS` as a JSON object; the single-vault `VOICE_VAULT_DIR` setting is used when `VOICE_VAULTS` is unset. `VOICE_EMBEDDING_MODEL` is required and must name a model your embeddings server serves. `VOICE_EMBEDDING_SERVER` defaults to `http://127.0.0.1:8080`, and `VOICE_SEARCH_INDEX_DIR` to `voice-vault-search` under `$XDG_DATA_HOME` (`~/.local/share`). Keep the index outside all vaults.

```sh
export VOICE_VAULTS='{"notes":"/path/to/Notes","work":"/path/to/Work"}'
export VOICE_SEARCH_INDEX_DIR="$HOME/.local/share/voice-vault-search"
export VOICE_EMBEDDING_SERVER=http://127.0.0.1:8080
export VOICE_EMBEDDING_MODEL=your-embedding-model
export VOICE_SEARCH_EXCLUDED_FOLDERS="templates,Voice Threads"
export VOICE_SEARCH_EXCLUDED_PATHS="Lists/_index.md,Lists/import-*.md"
voice-vault-search search "ideas about gardening" --limit 10
voice-vault-search search "ideas about gardening" --kind projects --vault notes --json
voice-vault-search index
voice-vault-search index --full
```

Results include vault name, relative path, exact top-level folder note kind (or `null` for a root note), score and passages. The score is the similarity in meaning plus up to 0.3 for matching words; use it to compare results within one search, not between searches. Excluded top-level folders, hidden (dot-prefixed) files and folders, and notes matching `VOICE_SEARCH_EXCLUDED_PATHS` are never indexed. `VOICE_SEARCH_EXCLUDED_PATHS` takes comma-separated glob patterns matched against each note's path relative to its vault (case-sensitive; `*` also matches `/`), for generated pages such as indexes; newly excluded notes drop out of the index on the next update. `VOICE_EMBEDDING_MODEL` is required. The default query and document prompt prefixes suit EmbeddingGemma; override them with `VOICE_SEARCH_QUERY_PREFIX` and `VOICE_SEARCH_DOCUMENT_PREFIX` for another model. Searches automatically catch up on changes. `index` indexes the delta; `index --full` rebuilds. A model or format change requires `index --full`. If embedding fails, `index --full` leaves the previous index intact; a delta update keeps the notes it finished and the next run continues from there. The command never writes to vault files. If embeddings fail, it exits with the server address and error.

## Fetch forwarded pages

When a forwarded capture is just one `http://` or `https://` link, intake can fetch the page and keep its Markdown in the note, with a titled link to the source above it. Set `VOICE_PAGE_FETCH_URL` to the base URL of a Firecrawl-compatible service. Intake posts to `/v2/scrape` with `formats: ["markdown"]`; set `VOICE_PAGE_FETCH_API_KEY` when the service needs one. `VOICE_PAGE_FETCH_TIMEOUT_SECONDS` defaults to 30 and is limited to 240 seconds so fetching remains within the worker lease. Without the service setting, a shared link is kept without fetching. A fetch error does not fail the capture: the note keeps the link and records that the page could not be fetched.

The page is fetched by the fetch service, not by intake, so it can reach whatever addresses that service can reach, and the fetched content is written into your vault (and published, if Git upload is on). Links to internal addresses (loopback, private, link-local and similar ranges) are refused, but run the service where it cannot reach hosts you would not want copied into notes, such as cloud metadata endpoints or private admin pages.

## Move capture folders

Changing `VOICE_INBOX` or `VOICE_THREADS` on a vault that already has notes does not move them. The one-time `voice-note-migrate-capture-folders` command moves the folders and repairs vault links, existing voice-note frontmatter, and job note paths. Stop intake before running it, and inspect the proposed changes with `--dry-run` first.

```sh
"$HOME/.local/venvs/voice-note-intake/bin/voice-note-migrate-capture-folders" \
  --vault /absolute/canonical/path/to/YourVault \
  --database "$VOICE_STATE_DIR/jobs.sqlite3" \
  --inbox-from "Voice Inbox" --inbox-to "Captures" \
  --threads-from "Voice Threads" --threads-to "Threads" \
  --dry-run
```

`--vault` and `--database` are required. `--inbox-from` and `--threads-from` default to `Voice Inbox` and `Voice Threads`. The destination names have no built-in default: pass `--inbox-to` and `--threads-to`, or set `VOICE_INBOX` and `VOICE_THREADS` to the new names before running. Afterwards start intake with the new `VOICE_INBOX` and `VOICE_THREADS` values.

## Validate the vault

The installed package includes the read-only validator, PyYAML, and markdown-it-py. No source checkout, service settings, or fixed vault name needed.

```sh
"$HOME/.local/venvs/voice-note-intake/bin/voice-vault-lint" \
  --vault /absolute/canonical/path/to/YourVault
```

Select the existing vault root, not `Voice Inbox/` or `Voice Threads/`. Use its full canonical path. Rejects relative paths, `..`, symlink roots/ancestors, filesystem root, and individual-note selectors. Reports descendant symlink directories and symlink/nonregular Markdown files without following them.

Checks all visible Markdown for YAML, tags, headings, and case collisions. Direct files in the configured `VOICE_INBOX` and `VOICE_THREADS` folders also get filename, timestamp, and thread-link checks; unset, they default to `Voice Inbox` and `Voice Threads`. Select the existing vault root, not either configured folder. Use its full canonical path. Excludes hidden files/directories and exempts Excalidraw content. Unrelated invalid notes can block Git upload. Only generated capture notes can be written or staged.

Exit `0`, no findings. Exit `1`, note paths and problems. Exit `2`, invalid path or command. Changes no files. Runs no Git. Git upload uses the same validator.

## Optional vault Git upload

Default `VOICE_VAULT_SYNC=false`, no remote access or inferred remote. Install Git. Choose an existing dedicated note checkout and remote branch, never this source checkout. Vault may be the checkout root or any visible subdirectory. Both paths must be absolute, canonical, and existing, without symlink ancestors or `..`. Rejects bare, linked-worktree, nested checkouts, and vault paths in Git metadata.

```sh
export VOICE_VAULT_SYNC=true
export VOICE_VAULT_REPO_DIR=/absolute/canonical/path/to/vault-checkout
export VOICE_VAULT_DIR=/absolute/canonical/path/to/vault-checkout/YourVault
export VOICE_VAULT_REMOTE=https://git.example.invalid/you/vault.git
export VOICE_VAULT_BRANCH=main
# Set Git identity in the selected checkout, not in global configuration:
git -C "$VOICE_VAULT_REPO_DIR" config user.name "Your Name"
git -C "$VOICE_VAULT_REPO_DIR" config user.email "you@example.invalid"
# Start intake with these plus the required ordinary intake environment settings.
# Or retry standalone publication using that same environment:
"$HOME/.local/venvs/voice-note-intake/bin/voice-note-vault-sync"
```

`VOICE_VAULT_REMOTE` requires an HTTPS/SSH URL or full canonical path to a local bare repository outside the checkout. No `origin` name or SCP shorthand. No source remote or private default key selected. `VOICE_VAULT_BRANCH` defaults to `main`. Checkout must be on that branch. Never put credentials in URLs.

Configure noninteractive credentials first. Git disables prompts, system/global config, environment overrides, and local hooks. HTTPS needs a repository-local credential helper or other preconfigured authentication. Optional `VOICE_VAULT_GIT_SSH_KEY` must name a canonical regular file. SSH quotes the path and uses batch mode with `IdentitiesOnly=yes`. Without it, normal noninteractive SSH authentication applies.

Upload checks the whole vault, protects pending changes in a temporary stash, permits only allowed fast-forwards, pushes without force, and verifies the exact remote branch commit. Stages only direct visible `.md` files with generated identity headers in the configured inbox and threads folders (`Voice Inbox/` and `Voice Threads/` by default). Other notes get checked, not staged. Never stashes or stages the writer's untracked inbox `.write.lock`. Keeps user stashes.

Rejects local deletions, unrelated staged/unstaged/untracked/renamed files, unrelated incoming/outgoing commits even if reverted, diverged histories, invalid notes, active Git operations, and source-checkout targets.

Worker uploads before completion notification. Sync failure keeps note/audio, reports `lint_or_sync`, and consumes shared retries. Failure notifications prove neither completion nor upload. Health does not check the remote or verify upload. Each Git command has a 60-second limit, not a total-job deadline. Stop other editors/Git clients during upload. Locks coordinate intake processes only.

#### Custom sync factory

With `VOICE_VAULT_SYNC=true`, `VOICE_VAULT_SYNC_FACTORY=module:callable` selects a Python callable instead of the built-in sync implementation. The module must be importable in the service environment. The callable receives these keyword arguments: `vault`, `state_dir`, `repo`, `remote`, `branch`, and `ssh_key`, using the configured values; it must return an object with a `run()` method. The built-in implementation also receives `inbox` and `threads`; custom factories do not, and read `VOICE_INBOX` / `VOICE_THREADS` themselves if they need the folder names. The same factory is used by the intake app and standalone sync command. Leave the variable unset to use the built-in implementation. [`plugins/`](../plugins/README.md#vault-publisher) has a publisher for a whole vault folder that sits beside a pull-only one.

Factories and their imported modules execute as trusted Python code with the service process's permissions. Only configure code you control and trust.

### Git recovery

Interrupted stash? Intake keeps it and `VOICE_STATE_DIR/vault-sync-recovery.json`. Upload stops until manual recovery. Record names paths, phase, stash, local commit/error. A crash can leave phase `stashing` without a stash ID. Check `git stash list` and its reflog. Missing ID does not mean nothing was saved.

Failed fetch/file-scope checks try to restore pending files/index, but keep the stash. Resolve conflicts manually. Allowed fast-forwards/local commits can remain after later check/push/verification failures. No destructive rollback, reset, clean, force push, or deletion of conflicted data.

To recover:

1. Stop intake. Back up repository, private recovery record, conflicted worktree/index, and stash. Inspect with `git stash show --include-untracked --patch <stash-object>`.
2. Check record, `git status`, and `git stash list`. Resolve/apply the stash in the selected repository. Fix note checks, file scope, and diverged histories. Compare local HEAD with the selected remote branch.
3. Verify all content recovered before `stash pop` or dropping stashes.
4. Then archive/remove the recovery record and restart/retry. Keep backups. Failed jobs stay failed.

## Retention and scope

Default archive cap 5 GiB, `VOICE_ARCHIVE_MAX_BYTES=5368709120`. No age expiry. Deletes oldest tracked completed originals first, never active, failed, unresolved, or untracked recordings. Not a filesystem quota. Total use can exceed it. Job endpoint reports deletions. State, upload storage, transcripts, and notes remain.

Set the cap, monitor disk use, and back up state, archive, and vault separately. Checks and uploads use your selected vault. Git upload defaults off. Never use the source-repository remote.

## Unit tests

For development, from source root. Local substitutes and temporary directories only. Ignores `VOICE_*` settings in your shell.

```sh
uv run --python python3.13 pytest -q
```

The plug-ins have [their own tests](../plugins/README.md#tests).

## Verify the installation

[Installed-package test](../tests/check_installed_intake.py). HTTP upload to notes, with local ASR/LLM/notification substitutes.

From source root, build/install outside source:

```sh
SOURCE_DIR="$(pwd -P)"
CHECK_TMP="$(mktemp -d)"
uv build --wheel --out-dir "$CHECK_TMP/dist" "$SOURCE_DIR"
uv venv --python python3.13 "$CHECK_TMP/venv"
uv pip install --python "$CHECK_TMP/venv/bin/python" "$CHECK_TMP"/dist/*.whl
uv pip check --python "$CHECK_TMP/venv/bin/python"
"$CHECK_TMP/venv/bin/python" "$SOURCE_DIR/tests/check_installed_intake.py" \
  --executable "$CHECK_TMP/venv/bin/voice-note-intake" \
  --work-dir "$CHECK_TMP/runs" --evidence "$CHECK_TMP/controlled-e2e.json"
```

Temporary loopback services and disposable paths. Tests abrupt restart after HTTP `202`, duplicate IDs with same/different audio, ASR/LLM `503` outages, invalid note JSON, notification failure/cache recovery, protected-output refusal, and zero-cap retention with unfinished/failed/unresolved recordings. Failure scenarios use `VOICE_MAX_RETRIES=2`. Also tests 27 validator cases and local Git upload, including rejection, recovery, and HTTP worker flow.

Success exits `0`, writes JSON `"result": "PASS"`. Proves local test behavior, not real inference or phone delivery. Keep `CHECK_TMP` outside source. `mktemp` honors `TMPDIR`. Retain JSON/logs for failures. Paths, logs, state, and stashes are private. Do not commit them. Without uv, use `python3.13 -m venv` and that environment's `python -m pip install`, with ensurepip support.

### Optional real-inference test

Reuse the installed package/check. Choose real ASR/LLM services and approved, nonprivate WAV speech. Synthetic speech works. Silence/private recordings do not. Match key words, not exact transcript/title. Example reminder to return library books tomorrow, match `return library books`. Review time meaning manually. "The next day" may mean "tomorrow".

```sh
export VOICE_ASR_URL='http://<your-asr-service>/v1/audio/transcriptions'
export VOICE_LLM_URL='http://<your-llm-service>/v1/chat/completions'
export VOICE_LLM_MODEL='<your-loaded-model>'
export VOICE_HTTP_TIMEOUT=60 VOICE_LLM_PRIMARY_TIMEOUT=60
"$CHECK_TMP/venv/bin/python" "$SOURCE_DIR/tests/check_installed_intake.py" \
  --executable "$CHECK_TMP/venv/bin/voice-note-intake" \
  --real-audio /private/path/to/synthetic-known-speech.wav \
  --expect-words return library books --real-timeout 180 \
  --work-dir "$CHECK_TMP/real-runs" --evidence "$CHECK_TMP/real-e2e.json"
```

Real mode sends unchanged WAV through installed `ExternalClients` and the actual LLM prompt/schema. No fake inference or inherited backup model, live output/topic, credentials, or Git settings. Uses isolated loopback, private state, a differently named canonical vault, and dedicated local bare Git remote.

Local notification receiver requires exact remote commit and note/thread bytes before completion. Saves the event for exact-ID verification. Installed validator, standalone upload retry, and SQLite check after shutdown must pass. Stops at two processing failures or the polling deadline. Real-service failures block acceptance. Substitutes cannot replace real inference.

Evidence is private, including synthetic audio, transcripts, notes/threads, service settings, logs, and full paths. Publish only reviewed checksums, environment, redacted command templates, results, and limits. Tests WAV on selected services, not iPhone codecs/uploads, Shortcuts, external ntfy, phone display, backup models, NFS, or live deployment.
