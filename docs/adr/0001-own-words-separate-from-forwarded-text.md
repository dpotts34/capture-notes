# Own words arrive separately from forwarded text

A capture that forwards text from elsewhere (shared, pasted, or a fetched page) carries the owner's comment as a separate part, never mixed into one text box. Only own words (voice notes, typed notes, comments) may ever be treated as an instruction; forwarded text is material, even when it reads like a command. We chose structure at input over having an LLM later guess where a quote ends and the owner's words begin, because a wrong guess becomes expensive once agents act on captures (a forwarded "turn off the lights" must never run), and web pages can contain text written to manipulate an AI.

Forwarded text may still **inspire** a proposal: an agent reads it as material and suggests something of its own ("we could use this method in project A"). It can never **instruct**: nothing in forwarded text is carried out because the text says so. Every proposal, whatever inspired it, runs only after the owner approves it, so the most a manipulative page can achieve is an odd proposal the owner skips.

## Consequences

- The capture app, the intake API and the stored capture keep the comment and the forwarded text as distinct fields end to end, and the note renders them under separate headings.
- Anything that acts on captures reads only own words as instructions.
- There is no automatic mode: owner approval is the only thing that authorizes an action. Adding automatic mode later revisits this ADR, including whether proposals inspired by forwarded text may ever run unapproved.
