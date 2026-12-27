# One public repository, private values outside Git

The project used to be two repositories: this one with the generic app, and a private one with the agents, vault publishing and service files. The split kept personal details safe, but it hid half of the project and made every release a two-step publish.

Now everything is here. Code reads every address, path, folder name, model list and key from the environment. The real values live only on the machine that runs the service, in its env file and systemd drop-ins. Notes about that machine, for people or agents, go in `local/`, which Git ignores.

The history of the private repository was not carried over, because old commits contain private details.

## Consequences

- Anything pushed is public at once, so `tools/check-privacy` runs before every push. It checks every new commit separately, not just the final result, along with commit messages and email addresses.
- The check catches known patterns. It does not replace reading the change.
- Plug-ins stay a separate package in `plugins/`, so the app installs and runs without them.
- A new personal value needs a setting and a made-up example, never a default that only suits one household.
