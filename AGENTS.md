# Capture notes: agent guide

The whole capture pipeline in one **public** repository: intake service and capture app, agent plug-ins, deployment files, speech proxies and patches. Start with `README.md` and `docs/architecture.md`. `GLOSSARY.md` defines the terms; use them.

If `local/AGENTS.md` exists, read it too. It describes the machine this checkout runs on and is not in Git.

## Everything here is public

- No real address, host name, home path, user name, vault name, key or note content, in any file, commit message, branch name or issue. Use settings, with examples like `127.0.0.1`, `example.invalid` and `/path/to/...`.
- A value that differs between installations becomes a `VOICE_*` setting, documented in `deploy/voice-note-intake.env.example`.
- `tools/check-privacy --install` enables the check that runs before every push. Never bypass it with `--no-verify`. A line marked `privacy: allow` is exempt; use that only for deliberate fixtures.
- A detail removed in a later commit is still published. Rewrite the unpushed commit instead.

## Where code goes

- `src/voice_note_intake/` is generic and works with no plug-in. It never names a particular agent or tool.
- `plugins/` holds code for particular tools and policies, behind the `VOICE_*_FACTORY` hooks. When a feature needs both, add the hook in `src/` first.
- Names still say "voice" (`voice_note_intake`, `VOICE_*`, `voice-note-intake`), from before typed and forwarded captures. Keep them.

## Rules that are easy to break

- Only the owner's own words may instruct an agent (`docs/adr/0001-own-words-separate-from-forwarded-text.md`).
- The worker holds a 300-second lease per job and does not renew it during a step. A slow new step finishes well inside that or renews the lease.
- A vault lint failure blocks all publishing.
- Changing source changes nothing that is running. Releases follow `deploy/README.md`.

## Checks

|Change|Command|
|---|---|
|App, privacy check|`uv run --python python3.13 pytest -q`|
|Plug-ins, `deploy/bin/`|the commands under Tests in `plugins/README.md`|
|Proxies|the local test in `proxies/README.md`|

## Diagrams

Use images, not `mermaid` blocks: the GitHub mobile app shows those as code. Edit the Mermaid source in `docs/diagrams/*.mmd`, then run the command at the top of `docs/diagrams/render.mjs` and commit the SVGs.

## Agent skills

- Issue tracker: `docs/agents/issue-tracker.md`
- Triage labels: `docs/agents/triage-labels.md`
- Domain docs: `docs/agents/domain.md`
