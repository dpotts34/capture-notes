# Architecture

One Python service, one small web app, a Markdown vault, and plug-ins for the agents. [GLOSSARY.md](../GLOSSARY.md) defines the terms.

## A capture, step by step

1. **Capture.** The app records, or takes text or a link with an optional comment. It writes the capture to IndexedDB on the phone before sending, and retries until intake confirms receipt.
2. **Receive.** Intake stores the original and a job row in SQLite, then answers `202`. Everything after this survives a restart.
3. **Write.** A worker takes the job through archive, transcription (or page fetch), formatting and writing. Each finished step is recorded, so a retry continues from there.
4. **Publish.** With Git upload on, the vault is linted, committed and pushed. A lint failure publishes nothing.
5. **Propose.** A proposer plug-in reads the finished note, searches the vault for related ones and returns zero or more proposals: a research note, learning material, a project update or a reminder.
6. **Decide.** The proposal waits in the app. The owner approves, skips or asks for changes, with a typed or spoken comment.
7. **Run.** A runner plug-in carries out an approved proposal and reports back with a token that works for that run only. The result note is linked from the capture. Reminders are sent by intake at their time.

## Parts

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/parts.dark.svg">
  <img alt="The capture app talks to the intake HTTP API, which stores jobs and proposals in SQLite. A worker sends jobs through speech recognition and a language model into the vault, then calls the vault sync hook. A proposal service calls the proposer and runner hooks." src="diagrams/parts.svg">
</picture>

| Hook | Setting | Here |
| --- | --- | --- |
| Vault sync | `VOICE_VAULT_SYNC_FACTORY` | `local_voice_vault_sync:create_vault_sync`; a built-in publisher is the default |
| Proposer | `VOICE_PROPOSER_FACTORY` | `local_voice_proposer:create_proposer`; none by default |
| Runners | `VOICE_RUNNER_FACTORY` | `local_voice_proposer:create_runner`; none by default |

## Choices worth knowing

- **Own words and forwarded text never mix** ([ADR 0001](adr/0001-own-words-separate-from-forwarded-text.md)). Only the owner's words can instruct an agent. Forwarded pages are material, whatever they say.
- **Approval is the only trigger.** There is no automatic mode. If a manipulative page does sway the proposer, the result is an odd proposal that you can skip.
- **Plug-ins, not a framework.** Each hook is one Python callable. The service knows nothing about any particular agent, and works with none.
- **SQLite and the file system.** One user and one machine don't need a message broker. Leases and recorded steps give the same durability.
- **No build step for the app.** Plain ES modules and CSS, cached by a service worker.
- **Vault search is hybrid.** Embeddings find related ideas; matching words find exact names, commands and error codes.
- **One public repository** ([ADR 0002](adr/0002-one-public-repository.md)). Private values live outside Git and a check runs before every push.
