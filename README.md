# Capture notes

Captures become Markdown notes. A capture is a voice recording, typed text, or forwarded text or a link, the last with an optional typed or spoken comment. Intake saves voice audio, uses speech recognition for voice notes, formats captures with a language model, writes notes and thread indexes, then notifies through ntfy or, optionally, Web Push to the capture app.

Captures arrive through the built-in [capture app](docs/quick-start.md#capture-app) (record, type or forward, then follow each note and decide on its proposals; with an on-device outbox, installable on a phone's home screen) or through an HTTP upload API, for example from an iPhone Shortcut. Forwarded links can be fetched as page text through a Firecrawl-compatible service. A plugin can propose follow-up work for each capture, reviewed in the app and optionally carried out by a runner plugin.

Single-user intake. Linux, Python 3.13+. Notes go in the inbox folder of your vault (`Voice Inbox/` by default, set with `VOICE_INBOX`; thread indexes go in `VOICE_THREADS`). Bring your own speech-recognition, language-model, and ntfy services. This project does not install models or inference servers.

## Start here

1. [Install and check](docs/quick-start.md#install). Local test services. No GPU or inference server needed.
2. [Configure and start](docs/quick-start.md#configure-and-start). Use compatible services. Keep settings outside source.
3. [Upload and check status](docs/quick-start.md#upload-and-check-status). HTTP `202` means received, not completed.
4. [Set up an iPhone Shortcut](docs/ios-shortcut.md) after a real upload works.

[Settings](deploy/voice-note-intake.env.example). The quick start also covers note validation, optional Git upload, audio retention, and recovery.

## Optional components

- [Forwarded page fetch](docs/quick-start.md#fetch-forwarded-pages): set `VOICE_PAGE_FETCH_URL` to a Firecrawl-compatible service. It can reach any address that service can reach.
- [Proposals](docs/quick-start.md#proposals): a proposer plugin (`VOICE_PROPOSER_FACTORY`) suggests research notes, learning material, project updates, and reminders. `voice-note-propose` runs it by hand on a capture or vault note. Runner plugins carry out approved proposals; see [Runner plugin](docs/quick-start.md#runner-plugin).
- [Push notifications](docs/quick-start.md#push-notifications): set `VOICE_WEB_PUSH_ENABLED` and `VOICE_WEB_PUSH_SUBJECT` to send capture, proposal, run-result and reminder notifications to the installed capture app through Web Push, with ntfy as the fallback.
- [Move capture folders](docs/quick-start.md#move-capture-folders): `voice-note-migrate-capture-folders` renames the inbox and thread folders of an existing vault.
- Vault search: the `voice-vault-search` command ships in the same package. Configure `VOICE_VAULTS` (or `VOICE_VAULT_DIR`), `VOICE_SEARCH_INDEX_DIR`, `VOICE_EMBEDDING_SERVER`, and the required `VOICE_EMBEDDING_MODEL` for search by meaning and exact words, filters, and index rebuilds. See the [quick start](docs/quick-start.md#search-a-vault).
- [Speech proxies](proxies/README.md). Separate Python/FFmpeg tools.
- [Native speech-recognition patch](patches/README.md). Checked against one upstream revision. No GPU build or inference claim.
- [Earlier test results](docs/sanitized-evidence.md). Historical evidence, not a test of your services or phone.

Develop reusable code here. Keep recordings, notes, credentials, settings, state, and private evidence outside source. Updating source does not deploy services.

## Safety and license

Loopback by default. No built-in authentication or TLS. Anyone who can reach the port can read proposals, captures and thread previews, approve or skip proposals, and start runner plugins. Runner run tokens travel in clear text over plain HTTP, and the capture app needs HTTPS or localhost for recording, clipboard reading, and home-screen install. Requests from other web origins are refused. Trusted private networks only; never expose intake directly to the internet. See the [exposure warning](docs/quick-start.md#configure-and-start). Tests with local substitutes do not prove real inference or phone delivery.

Original code, docs, checks, proxies, and local patch contributions use [Apache-2.0](LICENSE). Copyright 2026 dpotts34. Upstream material keeps its own terms. See [NOTICE](NOTICE) and [credits](THIRD_PARTY_NOTICES.md). Models, external tools, and inference runtimes are not bundled and have separate licenses.
