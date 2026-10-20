# AISHA — Autonomous Intelligent Super Human Assistant

A from-scratch Python 3.12 agent harness that reverse-engineers and combines the
best ideas from three open-source projects, without forking any of them:

- **Hermes Agent** (Nous Research) — the agent loop, tiered prompt assembly
  (stable → context → volatile), self-registering tools, skills, cron, and the
  message bus / session-routing model.
- **OpenCode v2** (`anomalyco/opencode`) — used as an external *backbone* over
  its HTTP/OpenAPI server (`opencode serve`), plus its permission model and
  `SKILL.md` skill format.
- **Odysseus** — workspace/database/session patterns and its HTTP chat surface,
  connectable as a backbone.

AISHA is **not** a fork or a merge. It is a new harness whose components
(config, provider catalog, agent loop, tool registry, skills, bot engine, cron,
backbones) are implemented here, informed by how those three projects solve the
same problems.

## What it does

- **Free models pre-installed.** The provider catalog ships with 14 providers
  tagged by which models are free (`src/aisha/providers/catalog.json`). Nvidia
  NIM is the default (free API key from [build.nvidia.com](https://build.nvidia.com)).
- **Three harnesses as backbones.** Route a task to `native` (AISHA's own loop),
  `opencode`, `hermes`, or `odysseus` — chosen by task type with health-aware
  fallback (`aisha backbones test`).
- **Bots live inside the harness.** Personas with a master prompt (`SOUL.md`),
  their own skills, model + fallbacks, isolated memory, and tool ACLs. Bots can
  message each other (`send_message`), delegate tasks (`delegate`) with hop
  limits and access control, and run scheduled jobs (`cron`).

## Install

```powershell
cd D:\Tools\AISHA
python -m venv .venv
.\.venv\Scripts\activate
pip install -e ".[dev]"
```

Copy `.env.example` → `.env` and set at least one provider key. For the free
default, get an `NVIDIA_API_KEY` from [build.nvidia.com](https://build.nvidia.com).

## Quick start

```powershell
aisha doctor                    # diagnose the install
aisha provider test --free      # ping the free-tier providers
aisha chat                      # interactive chat (AISHA core)
aisha ask "summarize this repo" # one-shot

aisha bot list                  # load the seeded bots
aisha bot talk coordinator      # talk to a persona
aisha bot send coder "review main.py"

aisha backbones test            # check opencode/hermes/odysseus reachability
aisha cron add "every 30 minutes" --bot coordinator "check the build status"
aisha cron run                  # run the scheduler in the foreground
aisha tasks                     # delegation task log
```

## Bots

Each bot is a folder in `bots/`:

```
bots/coordinator/
  bot.toml     # model, skills, tool ACL, messaging/hop limits
  SOUL.md      # the master prompt (persona + operating rules)
  skills/      # optional bot-local skills
  memory/      # isolated per-bot memory (bots can write here)
```

- `memory/shared/` is readable by every bot but **only the user** writes to it.
- Skills use the `agentskills.io` / OpenCode `SKILL.md` format (frontmatter +
  body). Bots propose new skills with the `propose_skill` tool; they are saved
  as **drafts** and only activate after `aisha skill approve <name>`.

## Backbones

`aisha backbones list` shows the router. Task types (`code`, `research`,
`docs`, `messaging`) map to backbones in `aisha.toml [router]`; each falls back
to the next healthy candidate and finally to `native`.

- **opencode** — auto-spawns `opencode serve` on port 4097 (or reuses
  `OPENCODE_SERVER_URL`).
- **hermes** — drives the Hermes CLI headlessly; the working one-shot flag is
  pinned in `docs/audit/hermes.md`.
- **odysseus** — talks to a running Odysseus workspace (`ODYSSEUS_URL`).

## Layout

```
src/aisha/
  config.py        # aisha.toml + .env + defaults
  providers/       # catalog.json, registry, OpenAI+Anthropic client, health
  core/            # events, tiered prompt, compression, agent loop
  tools/           # self-registering: shell, files, search, web, skill, bots, cron
  storage/         # SQLite: sessions, messages (FTS5), tasks, cron, bus log
  skills/          # SKILL.md loader + approval-gated drafts
  bots/            # manifest, bus, memory, manager (delegation + messaging)
  cron/            # scheduler (natural-language + 5-field cron)
  backbones/       # native, opencode, hermes, odysseus, router
  cli.py           # every subcommand
docs/audit/        # Phase-0 reverse-engineering notes on the three repos
tests/             # pytest suite
```

## Status

MVP: core loop, free-model providers, the three backbones, and the minimal bot
engine (personas, skills, CLI delegation, cron). Telegram/Discord channels are
deferred to a later phase. License undecided (Odysseus is AGPL-3.0).
