# Shared workspace memory

This folder is **read-only for bots**. Every bot can read the `.md` files here,
but only you (the user) write to them — via `aisha memory add --shared`, or by
editing the files directly.

Anything here is injected into each bot's context (volatile prompt tier), so
keep it short and durable: standing preferences, project facts, conventions,
and decisions that should outlive a single conversation.

Good entries are a line or two. Prefer many small files over one long one.

## Conventions
- `PROJECT.md` — what this workspace is, how to run/build it.
- `PREFERENCES.md` — how the user likes answers (tone, format, depth).
- `DECISIONS.md` — standing technical decisions and their rationale.
