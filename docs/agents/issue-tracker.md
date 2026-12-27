# Issue tracker: GitHub

Issues live in this repository. Use the `gh` CLI.

Everything here is public, and the push check does not see issue text. Leave out addresses, host names, vault names, note content and anything else about a real installation. Work that only concerns one machine is tracked outside GitHub.

- Create: `gh issue create --title "..." --body "..."`
- Read: `gh issue view <number> --comments`
- List: `gh issue list --state open`
- Sub-issue: `gh issue create --parent <parent> ...`
- Blocked by: `gh issue edit <child> --add-blocked-by <blocker>`
- Close: comment with the reason, then `gh issue close <number>`

Pull requests are not a request surface; open an issue first.
