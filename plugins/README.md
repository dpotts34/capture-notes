# Plug-ins

The agents and vault publishing that turn Capture notes from a note taker into the pipeline I use. They plug into the app's hooks and are optional. If you use other tools, read them as working examples of the [proposer](../docs/quick-start.md#proposals) and [runner](../docs/quick-start.md#runner-plugin) contracts.

| Module | Hook | What it does |
| --- | --- | --- |
| `local_voice_proposer:create_proposer` | `VOICE_PROPOSER_FACTORY` | Reads each new note and suggests follow-up work |
| `local_voice_proposer:create_runner` | `VOICE_RUNNER_FACTORY` | Carries out approved proposals with omp or Hermes |
| `local_voice_vault_sync:create_vault_sync` | `VOICE_VAULT_SYNC_FACTORY` | Publishes one vault folder and never pushes another |

Settings are listed in the [env example](../deploy/voice-note-intake.env.example). An example systemd drop-in is in [`deploy/systemd/`](../deploy/systemd/voice-note-intake.service.d/10-plugins.conf.example).

## Install

This project installs the app and the plug-ins together, outside the checkout:

```sh
cd plugins
export UV_PROJECT_ENVIRONMENT="$HOME/.local/venvs/voice-note-intake"
uv sync --python python3.13 --frozen --no-editable --no-dev \
  --reinstall-package voice-note-intake --reinstall-package capture-notes-plugins
```

`--reinstall-package` matters: the version numbers rarely change, and uv would otherwise reuse an old build.

## Proposer

Runs one fresh, non-interactive omp session for each completed capture. The session can read notes and run `voice-vault-search`, and is told to change nothing. It returns strict JSON; anything else is refused.

- Default model Sonnet 5.6 at medium effort (`VOICE_PROPOSER_MODEL`, `VOICE_PROPOSER_EFFORT`), working in `~/captures-agent` (`VOICE_PROPOSER_WORKDIR`).
- When something only the owner knows is missing, the proposal ends with up to three questions. The app shows them directly above the answer box.
- Earlier decisions and comments on the same capture are part of the prompt, so a revision builds on them.
- `voice-note-propose <request-id-or-note-path>` runs it by hand; `--dry-run` stores nothing.

The read-only boundary is an instruction plus a short tool list, not a sandbox: the session has a shell. Run it as a user whose access you are comfortable with.

## Runners

**omp** starts an interactive session in a new tab of a shared `Capture Pipeline` Tern session (a terminal and session manager), so you can watch it or step in. `VOICE_RUNNER_MODELS` lists the models offered when approving, and intake refuses any other.

**Hermes** posts one signed event to a Hermes webhook route. It is offered only when `VOICE_HERMES_WEBHOOK_URL` and `VOICE_HERMES_WEBHOOK_SECRET_FILE` are set. It is tested against a stand-in, not yet against a live route; see [`hermes/`](hermes/README.md).

Both get the same prompt structure: the approved proposal, the owner's comment and own words as the only instructions, forwarded material marked as reference, and exactly one place they may write. Results go to `Research Notes/`, `Learning Materials/` or one existing note under `projects/`; the folder names are settings.

## Vault publisher

For a Git checkout that holds two folders: a vault that agents write to, and one that only you write to, for example synced from your laptop.

```sh
VOICE_VAULT_DIR=/path/to/checkout/agent
VOICE_VAULT_REPO_DIR=/path/to/checkout
VOICE_VAULT_PULL_ONLY_DIR=personal
```

- Every change in the vault folder is linted, committed and pushed. The built-in publisher pushes only generated capture notes.
- Remote changes to the pull-only folder are accepted and **overwrite local edits** there. Local changes in it are never pushed, and a local commit that touches it stops publishing.
- A change anywhere else in the checkout stops the sync. Leave the setting empty when there is no such folder.
- Only the `main` branch is supported, `VOICE_VAULT_REMOTE` must match the checkout's `origin`, and nothing is ever force-pushed.
- Pending changes that conflict with the remote are kept under `refs/voice-note-intake/stash/`.

## Tests

The tests run against installed packages, not the source tree, so packaging mistakes show up. They use temporary Git repositories and stand-ins for omp, Tern, Hermes and ntfy.

```sh
cd plugins
export UV_PROJECT_ENVIRONMENT="$(mktemp -d)/venv"
uv sync --python python3.13 --frozen --no-editable \
  --reinstall-package voice-note-intake --reinstall-package capture-notes-plugins
"$UV_PROJECT_ENVIRONMENT/bin/python" -I -m pytest -q tests/
```
