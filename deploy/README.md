# Run it as a service

Files for running intake under systemd as your own user. Every value here is an example. Put real addresses, paths and keys in your env file and in drop-ins under `~/.config/systemd/user/`, not in this checkout.

| File | Purpose |
| --- | --- |
| `voice-note-intake.env.example` | All settings, with comments |
| `systemd/voice-note-intake.service` | The intake service |
| `systemd/voice-note-intake.service.d/10-plugins.conf.example` | Drop-in that turns on the [plug-ins](../plugins/README.md) |
| `systemd/voice-note-vault-sync.{service,timer}` | Publish vault edits made outside intake, every 30 seconds |
| `systemd/voice-note-vault-sync-alert.service`, `voice-note-vault-sync.service.d/`, `bin/vault-sync-alert` | One ntfy alert when publishing starts failing, a reminder every 6 hours, and a notice when it recovers |
| `systemd/speech/` | Units for the native speech engines and [proxies](../proxies/README.md), as run on a small CUDA GPU |
| `bin/voice-vault-search.example` | Wrapper that gives agents one search command with your settings |
| `setup-recordings-nfs.sh` | Mount an NFS export for the recording archive (root) |

## Set up

1. Install the app ([quick start](../docs/quick-start.md#install)), or the app with its [plug-ins](../plugins/README.md#install), into a virtual environment outside the checkout.
2. Copy the env example to `~/.config/voice-note-intake/env`, `chmod 600` it and fill it in. systemd doesn't expand `$HOME` there, so write full paths.
3. Copy the units you need to `~/.config/systemd/user/` and check `ExecStart` and `ReadWritePaths` against your paths. Copy `bin/vault-sync-alert` to `~/.local/share/voice-note-intake/bin/` if you use the alert.
4. Start it:

```sh
systemctl --user daemon-reload
systemctl --user enable --now voice-note-intake.service
curl --fail-with-body http://127.0.0.1:8791/health
```

To reach the app from a phone, put HTTPS in front of it on a private network, for example `tailscale serve`, and set `VOICE_CAPTURE_APP_URL` to that address.

## Release

Pulling new source changes nothing that is running. For each release:

1. Run the app and plug-in tests on the commit you are releasing.
2. Install it into a **new** virtual environment. Keep the old one.
3. Wait until no job or proposal run is active.
4. Back up the job database, for example with Python's `sqlite3` backup call, and check the copy with `PRAGMA integrity_check`. Back up the units and drop-ins you are about to change.
5. Point `ExecStart` in your drop-ins, and `VENV` in the search wrapper, at the new environment. Run `systemctl --user daemon-reload` and restart.
6. Check `/health`, the journal, and one real capture.

## Roll back

Never reset Git or delete state to undo a release.

1. Stop the service. Keep its logs and state.
2. Restore the backed-up drop-ins, which point at the old environment, then `daemon-reload` and start.
3. Restore the database only if the new version changed it in a way the old one can't read. Captures received since the backup are lost if you do.
4. If publishing was interrupted, stop everything that writes to the vault first, and keep every stash and recovery ref until its content is accounted for. See [Git recovery](../docs/quick-start.md#git-recovery).
