# Hermes runner route

Approving with Hermes posts one signed event to a Hermes webhook route. The route is meant to put the run into an existing conversation as a new, separate task. Hermes does the work with its own tools and reports with `voice_note_intake.run_report`, exactly as an omp run does.

**Status:** the runner is tested against a stand-in webhook. Delivery into a live conversation has not been verified; see [Not verified yet](#not-verified-yet).

## Intake side

```sh
VOICE_HERMES_WEBHOOK_URL=http://127.0.0.1:8644/webhooks/voice-proposal-run
VOICE_HERMES_WEBHOOK_SECRET_FILE=/path/to/route-secret
VOICE_HERMES_TARGET=default/Main
```

Hermes is offered only when the first two are set and the secret file exists. The URL is the route's URL from `hermes webhook list`. `VOICE_HERMES_TARGET` only names the conversation in the run's session reference, as profile and title.

The runner:

1. writes a mode-0600 report-token file and a status file in the intake state directory;
2. POSTs `{"event_type": "voice_proposal_run", "proposal_id", "run_id", "session_title", "prompt"}` with `X-Webhook-Timestamp` (Unix seconds) and `X-Webhook-Signature-V2`, the hex HMAC-SHA256 of `"<timestamp>.<raw body>"` keyed with the route secret;
3. reports `started` with `session_ref` `hermes://<target>?run=<run id>`;
4. waits for `run_report` to write the status file. If Hermes rejects the event, the run fails straight away. If nothing is reported within `VOICE_PROPOSAL_RUN_STALE_SECONDS`, it fails then.

The prompt has the same structure as the omp prompt. The report token is never in the event; the command names a token file that only intake and Hermes on the same host can read.

Hermes needs on its host: intake's Python environment (the prompt names the exact interpreter), write access to the vault, and `voice-vault-search` on its `PATH`.

## Route side

`install-route.sh` prints the setup, and runs it with `--yes`:

- copies `skills/voice-proposal-run/SKILL.md` into the profile's skills, so Hermes treats the run as a separate task, keeps to the boundary and reports;
- creates the route with `hermes webhook subscribe`, signed, delivering to the chosen conversation;
- sends `hermes webhook test`.

Set `HERMES_MAIN_CHAT_ID` and `VOICE_HERMES_WEBHOOK_SECRET_FILE`, and `HERMES_ROUTE_PROFILE` for a profile other than `default`. The script passes the secret as a command-line argument because `hermes webhook subscribe` has no file option; it is briefly visible in the process list.

## Not verified yet

From reading the Hermes source only:

- `hermes webhook subscribe` checks `--deliver` against built-in platforms and plug-ins. `local`, which a desktop conversation uses, is not among the built-in names and may be refused. A cron-job route can reach a local chat, but does not receive the event as its prompt.
- `--mirror-to-session` appends the text to the conversation. That alone may not start an agent turn.
- Routes bound to a profile are served at `/p/<profile>/webhooks/<name>` only when `gateway.multiplex_profiles` is on. The port defaults to 8644.
- The adapter allows 30 events a minute per route and 1 MiB bodies, and ignores repeats of the same timestamp and body.

Before relying on it, send a test event and check that it arrives in the right conversation, is kept apart from earlier work, and that the report reaches intake.
