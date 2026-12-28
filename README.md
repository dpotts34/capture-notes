# Capture notes

A self-hosted pipeline that turns passing thoughts into finished work. Speak, type or forward something from your phone. It becomes a Markdown note in your own vault, an agent suggests what to do about it, and nothing runs until you approve.

I built this for myself and run it at home. The whole project is here: the capture app, the intake service, the agents, the vault publishing and the service files. The parts that are only useful with my tools are optional plug-ins, so the app works without them.

[![Watch the film: what the app does, 62 seconds](docs/images/film-app.jpg)](https://dpotts34.github.io/capture-notes/#app)

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/how-it-works.dark.svg">
  <img alt="A capture goes from the phone to intake, through speech recognition and a language model, into the Markdown vault. A proposer agent then suggests a next step. You revise or approve it, a runner agent does the work, and the result note goes back into the vault." src="docs/diagrams/how-it-works.svg">
</picture>

- **Built not to lose a thought.** The phone keeps a capture until intake confirms it. Intake saves the original first, then works through a durable job queue that survives restarts and outages.
- **You stay in charge.** Agents only propose. You approve, skip, or say what should change, by typing or by voice.
- **Forwarded text is material, not instructions.** Your own words and forwarded text stay separate from the phone to the agent's prompt, and agents are told to act only on yours. Your approval is the backstop. See [the decision record](docs/adr/0001-own-words-separate-from-forwarded-text.md).
- **Any compatible AI service.** Speech recognition and note writing use OpenAI-style HTTP APIs, local or hosted. Agents are plug-ins.

[Architecture](docs/architecture.md) explains the parts and the choices behind them.

## What's in the repository

| Path | What it is |
| --- | --- |
| `src/voice_note_intake/` | Intake service, capture app (plain JavaScript, installable on a phone), job queue, note writer, vault linter, vault search |
| `plugins/` | The agents and vault publishing I use: proposer, runners for [omp](plugins/README.md#runners) and Hermes, and a Git publisher for a vault shared with a pull-only folder |
| `deploy/` | Settings example, systemd units, failure alerts, [release and rollback steps](deploy/README.md) |
| `proxies/` | HTTP proxies that put Nemotron speech recognition and Qwen3 speech behind OpenAI-style APIs |
| `patches/` | Small source patches for the native speech engines |
| `tests/`, `plugins/tests/` | Unit, HTTP and browser tests; no GPU or real AI service needed |

## My setup

How the pieces fit together at home, with the tools I use: Tailscale, Nemotron, Qwen, Obsidian, GitHub and omp.

[![Watch the film: my own setup, 69 seconds](docs/images/film-setup.jpg)](https://dpotts34.github.io/capture-notes/#setup)

## Get started

Linux, Python 3.13+, one user. You bring a speech-recognition service, a language model and [ntfy](https://ntfy.sh); no models are included.

1. [Install and check](docs/quick-start.md#install) with local test services.
2. [Configure and start](docs/quick-start.md#configure-and-start) with your own services. [All settings](deploy/voice-note-intake.env.example).
3. Open the [capture app](docs/quick-start.md#capture-app) on your phone, or send captures from an [iPhone Shortcut](docs/ios-shortcut.md).

Then, if you want them:

- [Proposals](docs/quick-start.md#proposals) and [runners](docs/quick-start.md#runner-plugin): write your own plug-in, or use [the ones here](plugins/README.md).
- [Push notifications](docs/quick-start.md#push-notifications) to the installed app, with ntfy as the fallback.
- [Vault search](docs/quick-start.md#search-a-vault) by meaning and exact words, for you and your agents.
- [Reading forwarded links](docs/quick-start.md#fetch-forwarded-pages) through a Firecrawl-compatible service.
- [Publishing the vault to Git](docs/quick-start.md#optional-vault-git-upload), checked by a linter first.

## Your settings stay yours

Real addresses, paths and keys belong in your env file and systemd drop-ins, outside this repository. If you push changes from a clone, run `tools/check-privacy --install` once: it checks every commit for private details before each push.

## Safety

Intake listens on loopback by default and has no login or TLS. Anyone who can reach its port can read captures, approve proposals and start agents. Use it only on a private network, and never expose it to the internet. Read the [exposure warning](docs/quick-start.md#configure-and-start) first.

## License

[Apache-2.0](LICENSE). Copyright 2026 dpotts34. Upstream material keeps its own terms: see [NOTICE](NOTICE) and [credits](THIRD_PARTY_NOTICES.md). Models and inference runtimes are not included and have separate licenses.
