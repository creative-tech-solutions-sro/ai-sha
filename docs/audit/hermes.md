# Hermes Agent — Codebase Audit (AISHA Phase 0)

Source clone: `D:\Tools\AISHA\study\hermes-agent` (read-only). All paths below are relative to the
clone root; line numbers are from the audited revision. Long-form docs under `website/docs/` are
cited where they match code (they are maintained as developer guides).

Repo shape: **facades + siblings** everywhere — `run_agent.py`, `model_tools.py`, `hermes_state.py`
(+ `hermes_state_*.py`), `gateway/run.py` (+ `run_*.py`), `cli.py` (+ `cli_*_mixin.py`). Find code by
topic: `grep -rn "def name" <stem>_<topic>.py`.

---

## 1. Agent loop

- `run_agent.py` = `AIAgent` facade only; the loop body is `agent/conversation_loop.py::run_conversation`
  (**line 1717**); the public wrapper lives in `agent/turn_facade.py` (`run_conversation` :22, `chat` :220).
- Turn phases are split across `agent/turn_*.py` (~40 modules): `turn_iteration_prep.py`,
  `turn_api_call.py`, `turn_api_error.py`, `turn_api_request.py`, `turn_overflow.py`,
  `turn_truncation.py`, `turn_recovery.py`, `turn_recovery_codex.py`, `turn_preflight.py`,
  `turn_response_intake.py`, `turn_finalizer.py`, `turn_stop_gates.py`, …; constructor wiring in
  `agent/agent_init.py`.
- Two entry points (`website/docs/developer-guide/agent-loop.md`):
  ```python
  response = agent.chat("Fix the bug in main.py")          # str
  result   = agent.run_conversation(user_message=..., system_message=None,
                                     conversation_history=None, task_id="task_abc123")  # dict
  # result: final_response, messages, metadata, usage
  ```
- **Turn lifecycle** (agent-loop.md:63-79): generate `task_id` → append user msg → build/reuse cached
  system prompt (`agent/prompt_builder.py`) → preflight compression check (>50% context) → build API
  messages per api_mode (OpenAI as-is / Responses items / `anthropic_adapter.py`) → inject ephemeral
  layers (budget warnings) → Anthropic cache markers → interruptible API call → if `tool_calls`:
  execute, append `role:"tool"`, loop; else persist session, flush memory, return.
- **Message format**: OpenAI-style dicts only (`system/user/assistant+tool_calls/tool`); reasoning
  stored in `assistant_msg["reasoning"]`. Strict alternation enforced: never two assistant/user rows
  in a row; only `tool` rows may be consecutive.
- **Interruptible calls**: `_interruptible_api_call()` runs HTTP in a background thread; main thread
  waits on response / interrupt event / timeout. Interrupt abandons the thread, discards the response,
  injects nothing (agent-loop.md:106-124).
- **Tool execution**: 1 call → main thread; N calls → `ThreadPoolExecutor` (interactive tools like
  `clarify` force sequential); results re-inserted in original call order. Flow: registry lookup →
  `pre_tool_call` hook → `tools/approval.py` danger check → handler → `post_tool_call` → append result.
- **Agent-level tools intercepted before dispatch** (`agent/tool_executor.py`,
  table `INLINE_TOOL_EXECUTORS` in `agent/inline_tool_executors.py`): `todo`, `memory`,
  `session_search`, `delegate_task` — they mutate agent state and return synthetic results.
- **Callbacks** (agent-loop.md:167-176): `tool_progress`, `thinking`, `reasoning`, `clarify`,
  `step`, `stream_delta`, `tool_gen`, `status` — the platform-facing progress surfaces.
- **Budget**: `IterationBudget`, default 500 (`agent.max_turns`); at 100% the agent stops with a work
  summary. Subagents get independent budgets from `delegation.max_iterations`
  (`DEFAULT_MAX_ITERATIONS = 250`, `tools/delegate_tool.py:105`).
- **Failover**: on 429/5xx/401/403 walk `fallback_providers` (config) —
  `resolve_runtime_with_fallback` (`hermes_cli/runtime_provider.py:1152`); 401/403 refresh creds first;
  a stalled Codex Responses turn (3 continuations with no text/tool call) fails over with reason
  `incomplete_response`. Auxiliary chains (vision/compression/web extraction) are separate:
  `auxiliary.*`.
- **Compression**: preflight at >50% context, gateway auto-compress at 85%; memory flushed first,
  middle turns summarized, `compression.protect_last_n` (default 20) kept intact, tool-call/result
  pairs never split, **new child session id** (lineage). Only compression may mutate past context —
  per-conversation prompt caching is the repo's sacred invariant (root `AGENTS.md`).

## 2. Prompt assembly (stable → context → volatile)

Three tiers built by `agent/system_prompt.py` + `agent/prompt_builder.py`
(`website/docs/developer-guide/prompt-assembly.md`):

| Tier | Contents |
|---|---|
| stable | `SOUL.md` identity, tool guidance, platform hint |
| context | caller `system_message`, project context files, worktree git snapshot |
| volatile | skills index, `MEMORY.md`, `USER.md`, memory-provider block, timestamp/session/model line, runtime env hints (ends with cwd) |

- Context-file priority: `.hermes.md` → `AGENTS.md` → `CLAUDE.md` → `.cursorrules`.
- **Byte-stable invariant**: past prompt bytes never change mid-conversation (except compression);
  slash commands that alter prompt state defer to next session with `--now` opt-in.
- Mid-conversation injections (skills, budget warnings, memory nudges) ride the **user message /
  tool result**, never the system prompt — same caching reason.
- Skill slash commands are injected as a **user message**, never into the system prompt
  (`hermes_cli/AGENTS.md`; `agent/skill_commands.py`).

## 3. Provider runtime

- `hermes_cli/runtime_provider.py::resolve_runtime_provider()` (**:1041**) — 9-rung ladder, returns
  `{provider, api_mode, base_url, api_key, source, ...}`.
- Valid api modes (`_VALID_API_MODES`, **:135**): `chat_completions`, `codex_responses`,
  `anthropic_messages`, `bedrock_converse`, `codex_app_server` (+ plugin transports).
  Resolution order: explicit `api_mode` → provider detection → base-url heuristics → default
  `chat_completions` (agent-loop.md:53-57). All modes converge on OpenAI-style internal messages.
- `auth.py` (credentials: `.env` secrets, OAuth flows), `models.py` (model catalog/lists).
- **Nvidia NIM** is a built-in model-provider plugin: `plugins/model-providers/nvidia/__init__.py`
  — `env_vars=("NVIDIA_API_KEY",)`, `base_url="https://integrate.api.nvidia.com/v1"`, aliases
  `nvidia-nim`/`nim`.
- **Custom OpenAI-compatible endpoint** (two ways, `cli-config.yaml.example`, `_config_version: 51`):
  ```yaml
  model:
    provider: custom
    base_url: http://127.0.0.1:8000/v1
    model: my-model            # or via -m
  # or a named provider:
  providers:
    mynim:
      base_url: http://host:8000/v1
      key_env: MY_KEY          # or api_key / key_cmd
      api_mode: chat_completions
      extra_headers: {...}
      extra_body: {...}
      request_timeout_seconds: 120
  ```
  Legacy `custom_providers:` list still parsed. Per-run: `hermes -z ... --provider custom --base-url ...`.
- `.env` = **secrets only** (keys/tokens); behaviour knobs go to `config.yaml` (root `AGENTS.md`).
- Config loaders: `load_cli_config()` (CLI), `load_config()` (subcommands),
  `config_effective.load_user_config_effective()` (gateway/cron, no defaults — presence-sensitive).

## 4. Tool registry & dispatch

- `tools/registry.py` — dependency-free singleton `ToolRegistry` (**:462**) holding `ToolEntry`
  (**:216**) keyed by name. Each `tools/*.py` self-registers at import:
  ```python
  registry.register(name="terminal", toolset="terminal", schema={...},
                    handler=..., check_fn=..., requires_env=[...], is_async=False, emoji="…")
  ```
- **Discovery**: `discover_builtin_tools()` (**registry.py:121**) AST-scans `tools/*.py` for
  top-level `registry.register()` calls and imports only those (helpers skipped); then MCP tools
  (`tools/mcp_tool_discovery`) and plugin tools (`hermes_cli.plugins.discover_plugins`).
  Discovery registers the schema, but a tool is exposed only if a **toolset** names it.
- `toolsets.py` — single `TOOLSETS` dict (browser, terminal, web, memory, skills, delegation,
  cronjob, …) + `_HERMES_CORE_TOOLS` default bundle. Enable/disable per platform:
  `tools.<platform>.enabled/disabled`.
- **Schema collection**: `model_tools.get_tool_definitions(enabled, disabled, quiet)` → resolve
  toolsets → `registry.get_definitions()` (runs `check_fn` gating) → dynamic post-processing of
  `execute_code` / `browser_navigate` cross-references (never name other toolsets' tools statically).
- `check_fn`: TTL-cached process-wide keyed by `hermes_home_key()`; exceptions = unavailable;
  reads secrets via `agent.secret_scope.get_secret` (never bare `os.getenv`).
- **Dispatch**: model `tool_call` → `model_tools.handle_function_call(name, args, task_id, user_task)`
  → agent-level intercept → `pre_tool_call` hook → `registry.dispatch()` (async handlers bridged via
  `_run_async()`) → result string → `post_tool_call`. Two error wrappers guarantee the model always
  gets JSON: `{"error": "..."}` (`registry.dispatch` + `handle_function_call`), never exceptions.
  Exception: multimodal envelope `{"_multimodal": true, "content": [...], "text_summary": ...}`.
- **Approval** (`tools/approval.py`): `DANGEROUS_PATTERNS` `(regex, description)` tuples (rm -rf,
  mkfs/dd, DROP/DELETE w/o WHERE, `> /etc/`, systemctl stop, `curl | sh`, fork bombs…);
  `detect_dangerous_command(cmd)` → CLI prompt / gateway async approval / optional auxiliary-LLM
  smart approval. Per-session state; "allow permanently" → `config.yaml::command_allowlist`.
  Unattended runs bypass: `HERMES_YOLO_MODE=1`, `HERMES_ACCEPT_HOOKS=1`.
- Terminal backends: local/docker/ssh/singularity/modal/daytona/vercel_sandbox
  (`tools/environments/*`).

## 5. Session storage (SQLite + FTS5 + lineage)

Docs: `website/docs/developer-guide/session-storage.md`. Facade `hermes_state.py` +
`hermes_state_{schema,fts,search,compression,common,...}.py`.

- **DB path**: `get_hermes_home() / "state.db"` (`hermes_constants.py`) — `~/.hermes/state.db`
  default, `~/.hermes/profiles/<name>/state.db` for a profile, else `$HERMES_HOME/state.db`.
  Never hardcode `~/.hermes` (rule HX001). WAL mode; `-wal`/`-shm` sidecars alongside.
- **Tables**: `sessions`, `messages`, `session_model_usage`, `messages_fts` (FTS5),
  `messages_fts_trigram` (CJK/substring), `messages_fts_cjk`, `state_meta`, `gateway_routing`,
  `compression_locks`, `async_delegations`, `delivery_obligations`, `runtime_epoch`,
  `session_admissions`, `worker_executions`, `worker_receipts`, `schema_version`.
- `sessions` (abridged, `SCHEMA_SQL` in `hermes_state_common.py`): `id PK, source, user_id, model,
  model_config, system_prompt, parent_session_id FK→sessions, started_at, ended_at, end_reason,
  message_count, tool_call_count, input/output/cache_*/reasoning_tokens, billing_*,
  estimated/actual_cost_usd, title, api_call_count` + gateway columns (`session_key`, `chat_id`,
  `chat_type`, `thread_id`, `display_name`, `origin_json`, `cwd`, `git_branch`, `profile_name`,
  `archived`, `pinned`, `rewind_count`, …). Indexes on `source`, `parent_session_id`,
  `started_at DESC`, unique non-NULL `title`.
- `messages`: `id AUTOINCREMENT, session_id FK, role, content, tool_call_id, tool_calls(JSON),
  tool_name, timestamp(real epoch), token_count, finish_reason, reasoning/reasoning_content/
  reasoning_details(JSON), codex_* items` + `api_content` (byte-fidelity replay sidecar),
  `active` (compaction generations; archives are `active=0` — do not dedupe),
  `message_uid` (32-hex uuid4, stable across rewrites), `absorbed_message_uids`, `tool_call_uids`.
- **FTS5** external-content table on `(content, tool_name, tool_calls)` kept in sync by triggers
  gated on `state_meta` rebuild markers; trigram twin for CJK (cron and subagent rows excluded from
  trigram at schema v29/v30). Search API: `db.search_messages(query, source_filter=…,
  role_filter=…)` with `_sanitize_fts5_query()`, returns `snippet` (`>>>match<<<`), 1-msg context.
- **Lineage**: `parent_session_id` chains — compression/rotation creates a child session; recursive
  CTE queries in session-storage.md:513-531.
- **Schema version 31**; declarative column adds via `_reconcile_columns()`, version-gated chain for
  migrations (v31 = message_uid backfill + insert trigger).
- **Write contention**: 1s sqlite timeout, app-level retry budgets (20s routine / 60s transcript /
  0.5s activity, jitter 20-150ms), `BEGIN IMMEDIATE`, WAL checkpoint every 50 writes. Failure ends
  turn with `session_persistence_failed:locked`.
- **Gateway is the only writer of canonical sessions**; CLI/TUI/Desktop/API/ACP/cron are clients
  over `/api/ws`. Read-only browsing (dashboard, `hermes sessions list`) opens `mode=ro`.
- API: `SessionDB()` / `create_session` / `append_message` / `get_messages_as_conversation` /
  `search_messages` / `export_session` / `prune_sessions(older_than_days=…)`.

## 6. Cron subsystem

Docs: `website/docs/developer-guide/cron-internals.md`. Files: `cron/jobs.py` (model + storage),
`cron/scheduler.py` (tick/execution/delivery), `cron/occurrences.py`, `cron/delivery_queue.py`,
`tools/cronjob_tools.py` (model tool), `hermes_cli/cron.py` (CLI).

- **Storage**: `~/.hermes/cron/jobs.json`, atomic temp-file+rename, cross-process flock
  (`_jobs_lock` jobs.py:290) + per-job fire fence (`_fire_job_lock`:344, `fire_claim_fence`:406).
- **Job record** (cron-internals.md:38-64):
  ```json
  {"id":"a1b2c3d4e5f6","name":"Daily briefing","prompt":"…",
   "schedule":{"kind":"cron","expr":"0 9 * * *","display":"0 9 * * *"},
   "skills":["ai-funding-daily-report"],"deliver":"telegram:-1001234567890",
   "repeat":{"times":null,"completed":42},"state":"scheduled","enabled":true,
   "next_run_at":"…Z","last_run_at":"…Z","last_status":"ok","created_at":"…Z",
   "model":null,"provider":null,"script":null}
  ```
- **Schedule formats** — `parse_schedule()` (`cron/jobs.py:783`): relative delay `30m/2h/1d`
  (one-shot), interval `every 2h`, 5-field cron expr, ISO timestamp. Also `_natural_every_to_cron`
  (:730), `parse_duration` (:673).
- **States**: `scheduled | paused | completed | running`. `last_status` literals:
  `ok | delivery_queued | error | delivery_failed | blocked_config` — consumers must map each
  explicitly, never test `== "ok"` for "user got result".
- **Model surface**: one `cronjob_manage` tool with `create/list/update/pause/resume/run/remove`.
- **Scheduler**: tick every 60s (`scheduler.py`), due filter `next_run_at <= now && state ==
  scheduled`; per due job: claim → fresh `AIAgent` (no history, `cronjob` toolset disabled =
  recursion guard) → load skills in order → run prompt → deliver → advance `next_run_at`.
  Key fns: `run_job` (:2554), `run_one_job` (:2809), `drain_delivery_queue` (:1367).
- **Missed-occurrence contract** (`cron/jobs.py::_evaluate_due_job`): provisional pre-dispatch
  advance with `pending_slot` stamp, one restore for lost slots, at-most-once per
  `scheduled_instant` via executions ledger, late-within-grace fires late (grace = half period
  clamped [120s, 2h]), past grace = one `catch_up` fire or logged skip
  (`cron.catch_up_missed: false`), one-shots past 120s grace retired. Fire-claim lease 300s with
  60s heartbeat (`scheduler.py`).
- **Pluggable trigger**: `cron.provider` config → `resolve_cron_scheduler()`
  (`cron/scheduler_provider.py`): empty = in-process ticker; `chronos` = managed webhook fire
  (`POST /api/cron/fire`) for scale-to-zero. Fallback to built-in always — execution/delivery stay
  in `run_job()`/`_deliver_result()` regardless of provider.
- **Delivery targets**: `origin` | `local` (`~/.hermes/cron/output/`) | `platform` (home channel) |
  `platform:<target>` | `platform:<chat>:<thread>`; e.g. `telegram:-1001234567890:17585`,
  `slack:#engineering`, `discord:#channel`, `email:alerts@example.com`, `bot-chat[:profile]`.
  Targets resolved at fire time. Queued delivery goes through durable `cron/deliveries.db`
  (`pending → delivering → delivered|failed|suppressed|unknown`), drained by a live gateway.
- Response wrapping (`cron.wrap_response`, header/footer), `[SILENT]` prefix suppresses delivery;
  cron output is NOT mirrored into the target chat's session history.
- **Job timeouts**: pre-run script default 3600s (`HERMES_CRON_SCRIPT_TIMEOUT`,
  `cron.script_timeout_seconds`); agent runs use inactivity budget `HERMES_CRON_TIMEOUT`
  (default 600s idle, 0 = unlimited). Fallback providers + credential pool passed into the agent
  (pinned jobs `provider/model/base_url` get no global fallback chain).
- CLI: `hermes cron list|create|edit|pause|resume|run|remove`. One gateway process per host ticks
  every profile's store (profile-keyed bookkeeping).

## 7. Gateway session routing

Docs: `website/docs/developer-guide/gateway-internals.md`. `gateway/run.py` = `GatewayRunner`
facade over `run_{startup,adapters,inbound,turn,busy,notifications,shutdown}.py`; plus
`gateway/session.py`, `gateway/pairing.py`, `gateway/platform_registry.py`.

- **Session key format** (`gateway/session.py`):
  ```
  agent:{namespace}:{platform}:{chat_type}:{chat_id}
  e.g. agent:main:telegram:private:123456789   (default profile)
       agent:work:telegram:private:123456789   (multiplexed profile "work")
  ```
  Built only via `build_session_key()` (**session.py:686**); namespace from
  `_session_key_namespace()` (**:665**, profile name, `main` default, `main~` for a profile literally
  named `main`). Thread-aware platforms fold thread ids into chat_id. Never construct keys manually.
- **Adapter interface**: every platform = `plugins/platforms/<name>/` (adapter.py + plugin.yaml)
  extending `BasePlatformAdapter` (`gateway/platforms/base.py`): `connect()` / `disconnect()` /
  `send()`; inbound normalized to `MessageEvent` → `handle_message()`. Deferred loaders in
  `gateway/platform_registry.py` (platform SDKs import only when needed).
- **Message flow** (gateway-internals.md:467-479): adapter → two-level guard → `_handle_message()`
  → session key → authz → slash dispatch → running-agent check → create `AIAgent` → reply via adapter.
  Guard L1 = base adapter `_active_sessions` (queue + interrupt event); L2 = runner `_running_agents`
  (intercepts `/stop /new /queue /status /approve /deny`, inline-dispatched to avoid races).
- **Authorization (in order)**: 1) per-platform allow-all (`TELEGRAM_ALLOW_ALL_USERS`), 2) platform
  allowlist (`TELEGRAM_ALLOWED_USERS`), 3) DM pairing codes (`gateway/pairing.py`, `/pair`, persisted),
  4) global allow-all (`GATEWAY_ALLOW_ALL_USERS` / `gateway.allow_all_users`), 5) default deny.
- **Local authority auth**: capabilities `session:read|create|control|respond` on the canonical
  WebSocket; native HTTP uses one-use 30s tickets (`session-ticket` → `X-Hermes-Gateway-Ticket`,
  loopback peer only, no Origin). Cross-profile selectors → 403 `profile_scope_mismatch`.
- Session persistence: `SessionStore` / `AsyncSessionStore` (`gateway/session.py:768/:785`) over the
  profile's `state.db`; sessions row carries `session_key`, `chat_id`, `chat_type`, `origin_json`.
- Slash pipeline: `resolve_command()` (`hermes_cli/commands.py`, single `COMMAND_REGISTRY`) →
  `GATEWAY_KNOWN_COMMANDS` → handler table `_handle_<name>_command` on `gateway/slash_commands_*.py`
  mixins, gated by `CommandDef.busy_policy` / `gateway_config_gate`. No elif ladders.
- Token locks (`acquire_scoped_lock`) prevent two profiles sharing a bot token (startup conflict →
  exit 78); PID file `~/.hermes/gateway.pid` profile-scoped; multiplex = one process serving default +
  every live `profiles/*`.

## 8. Skills (SKILL.md, discovery, slash, agentskills.io)

Docs: `website/docs/developer-guide/creating-skills.md`, `user-guide/features/skills.md`, `skills/AGENTS.md`.

- **Format**: directory with required `SKILL.md` + optional `scripts/`, `references/`. Frontmatter:
  ```yaml
  ---
  name: my-skill
  description: …            # shown in skills_list / search
  version: 1.0.0  author: …  license: MIT
  platforms: [macos, linux, windows]         # omit = all
  metadata:
    hermes:
      tags: [Category, Subcategory]
      requires_toolsets: [web]   requires_tools: [web_search]
      fallback_for_toolsets: [browser]   fallback_for_tools: [browser_navigate]
      config: [{key, description, default, prompt}]     # → skills.config.* in config.yaml
      blueprint: {schedule, deliver, prompt, no_agent}  # skill that is also a cron automation
  required_environment_variables: [{name, prompt, help, required_for}]   # secrets → ~/.hermes/.env
  required_credential_files: [{path, description}]                       # files, mounted into sandboxes
  ---
  # Title / When to Use / Quick Reference / Procedure / Pitfalls / Verification
  ```
- **Discovery tiers** (resolve like `skill_view`, `agent/prompt_builder.py:1251`,
  `agent/skill_utils.py`): project > local (`~/.hermes/skills/`) > `skills.create_dir` > external
  dirs (`skills.external_dirs`, `get_external_skills_dirs()` **skill_utils.py:337**), plus bundled
  `skills/` and `optional-skills/`. Same-name skills in one tier = ambiguous, refused.
- **Slash invocation**: `agent/skill_commands.py` scans SKILL.md files
  (`scan_skill_commands` :516, `get_skill_commands` :607) → `/<skill-name>` resolves
  (`resolve_skill_command_key` :795) → `_build_skill_message` (:366) /
  `build_skill_invocation_message` (:816) injects the skill body as a **user message**
  (stacking: `split_stacked_skill_commands` :835). Gateway path: `slash.exec`/`command.dispatch`
  returns `{type:"skill", name, message, display}` then rides normal `prompt.submit`.
- **Model tools**: `skills_list` (category filter), `skill_view(name, file_path=…)` (read-before-write
  for `skill_manage`), `skill_manage` (create/update — **not offered in one-shot runs**).
  Progressively disclosed: system prompt holds only an index; bodies load on demand. Compaction
  demotes stale skill bodies to `[skill_view] … reload with skill_view(name='…')` markers
  (`agent/context_compressor.py:846+`).
- **Template tokens** in SKILL.md: `${HERMES_SKILL_DIR}`, `${HERMES_SESSION_ID}`; inline shell
  `` !`cmd` `` snippets **off by default** (`skills.inline_shell`, trusted sources only, 4000-char cap).
- **agentskills.io compat**: frontmatter honors the open standard (`tools/skills_tool.py:636`
  reads `metadata.hermes.*` first, :688 optional `compatibility` field); README claims compatibility;
  Hub installs via `hermes skills install` / `publish` / `tap add`, served from GitHub ids,
  `skills-sh/…` ids, or `/.well-known/skills/index.json`. Trust ladder: `builtin` → `official` →
  `trusted` (openai/anthropic/huggingface) → `community` (scanner; `dangerous` verdicts blocked).
- Curator (`agent/curator.py`) archives unused skills to `~/.hermes/skills/.archive/` (never deletes;
  hub-installed skills off-limits).

## 9. Headless / non-interactive mode (CRITICAL)

Docs: `website/docs/reference/cli-commands.md` § "`hermes -z <prompt>` — scripted one-shot" (:210-255).

### Canonical one-shot

```bash
hermes -z "Summarize this repo" \
  --provider openrouter --model openai/gpt-5.5 \
  -t terminal,file,web \
  --usage-file /tmp/usage.json
# stdout = final response text ONLY (no banner, spinner, tool previews, Session: line)
```

- Flag defined at `hermes_cli/_parser.py:148` (`add("-z", "--oneshot", metavar="PROMPT")`);
  top-level flag block :145-174. Companions pair at top level **without `chat`**: `-m/--model` (:161,
  also `HERMES_INFERENCE_MODEL`), `--provider` (:164, no `choices=` — config `providers:` names valid),
  `--usage-file` (:154, no effect outside `-z`), `-t/--toolsets` (:174), `--reasoning`, `-r/--resume`,
  `-s/--skills`, `--in`. Pre-argparse flags `--profile`/`-p` at `_parser.py:16`.
- **Dispatch path**: `main._run_oneshot_from_args` (**main.py:3047**) →
  `gateway_chat_startup.launch_gateway_chat` (:33) → `gateway_chat.launch_from_args` (:336) →
  `async with connect_gateway() as client` (**gateway_chat.py:172**).
  `connect_gateway()` (**gateway_client.py:262**) **ensures/starts the profile's gateway daemon**
  (`ensure_gateway_runtime(home, idle_exit=True)` :288) and runs the turn over its WebSocket with a
  one-use session ticket — cold start boots a daemon; it self-exits once idle. Turn runs with
  `view.unattended = True` (:235); session `source = "oneshot"` (hidden from pickers, `--source tool`
  for third-party integrations). A dormant in-process runner exists at `hermes_cli/oneshot.py::run_oneshot`
  (:238, entered via `main._run_and_exit_oneshot` :137) but has no live dispatch site.

### Exit codes (`-z`)

| code | meaning |
|---|---|
| 0 | turn completed |
| 1 | completed turn produced **no text** (also: `run_oneshot` malfunction) |
| 2 | failed / partial / `completed:false` (budget, stopped) — **also usage errors before the run** |
| 130 | interrupted (KeyboardInterrupt) |

Judge by exit code or `--usage-file` flags, not by stdout emptiness. These differ deliberately from
`chat -q`/`-Q` (which exit `1` for failed/partial and `0` for an empty completed turn).

### `--usage-file` JSON

`estimated_cost_usd, input/output/cache_read/cache_write/reasoning/total_tokens, api_calls, model,
provider, session_id, service_tier, completed/failed/partial/interrupted, turn_exit_reason`
(e.g. `max_iterations_reached(3/3)`), plus `auxiliary{…, by_task}` for side LLM calls and
`total_including_auxiliary`. **Written even when the run fails**; a broken write never masks the run.

### Other non-interactive entry points

```bash
hermes chat -q "QUERY"                    # single query; exits on non-TTY / --oneshot / -Q
hermes chat -Q "QUERY"                    # quiet = answer and exit
hermes chat -q "…" --format stream-json   # JSONL event stream (richer than -z)
hermes chat --query-file path.txt -       # stdin
hermes chat --oneshot -q "…"              # transcript incl. tool output; source=oneshot
hermes-agent --query "summarize README.md" # minimal runner binary (separate from `hermes`)
```
- `hermes chat -q` runner: `hermes_cli/cli_single_query.py::_run_single_query_mode` (:470) /
  `_run_quiet_single_query`.
- Approvals: `-z` turns are unattended — approval prompts bypassed (`HERMES_YOLO_MODE=1`,
  `HERMES_ACCEPT_HOOKS=1`); `approvals.single_query_mode` still applies to `-q` turns.
- One-shot footprint caps: `skill_manage` not offered; `delegation.oneshot_max_children` default
  `2` (config.md:3008, 0 = unlimited).
- `hermes model` (cli-commands.md:257) = interactive provider/model setup wizard (API keys, OAuth,
  custom endpoints, writes default to config.yaml) — run once in setup, not per call. `/model` is the
  in-session variant.

## 10. Delegation (`tools/delegate_tool.py`)

- Handler `delegate_task()` (**:496**); schema `DELEGATE_TASK_SCHEMA` (**:704**):
  ```json
  {"tasks":[{"goal":"…","context":"…","output_schema":{…},"images":["…"],"group":"g"}],
   "action":"spawn|list|steer|stop","subagent_id":"…","message":"…"}
  ```
  Legacy single `goal`/`context` accepted (wrapped to one-entry batch); per-task `role` legacy
  (capability is depth-derived). `background` deprecated/unadvertised — top-level delegations are
  always background; **finite sessions** (one-shot CLI, cron) instead join children and return
  results in the same tool call (`_model_background_value` :790).
- Child = isolated context + own terminal session + own toolset; **only the final summary returns**.
  Restrictions: children cannot call `clarify`, `memory`, `cronjob`; `delegate_task` only for
  `orchestrator` role while depth < `delegation.max_spawn_depth` (default 2).
- Roles `_ROLES = {leaf, orchestrator}` (**:60**). Config knobs `delegation.*`:
  `max_concurrent_children` (default 3), `max_iterations` (250), `independent_completions`,
  `max_spawn_depth`, `child_timeout_seconds`, `orchestrator_enabled`, `subagent_auto_approve`,
  `inherit_mcp_toolsets`, `oneshot_max_children` (default 2), `provider`/`model` pin
  (otherwise children inherit parent model).
- Batch → `_build_children` (:424) → per-child `_run_single_child` (:346); results JSON with one
  entry per task (or dispatch handle when background). `output_schema` validated with one bounded
  correction retry; a miss keeps `status: completed` + `schema_valid:false` + raw `summary`.
- Live transcripts: `cache/delegation/live/<id>/task-<n>.log` (side channel, zero prompt impact);
  `action=list` exposes ids/goals/status/transcripts; `steer` injects text into a running child's next
  tool result; `stop` ends early (partial result still returns).
- Agent-level intercept: `delegate_task` handled by the agent loop (`agent/tool_executor.py` /
  `run_agent._dispatch_delegate_task`) before `handle_function_call`.
- Durability: background delegation is **process-local** — restart-surviving work uses `cronjob` or
  `terminal(background=True, notify_on_complete=true)`. Stop fan-out goes through
  `async_delegation.interrupt_for_session` on every stop surface.
- Subagent sessions stored with `source='subagent'` and `$._delegate_from` marker in `model_config`
  (schema v16/v30) so pickers/FTS trigram stay clean.

## 11. Profiles (`hermes -p <name>` / HERMES_HOME)

- Flag parsed **pre-argparse**: `PRE_ARGPARSE_INHERITED_FLAGS = [("--profile", True), ("-p", True)]`
  (`hermes_cli/_parser.py:16`) so profile selection happens before the full parser (and its imports).
- Applied by `hermes_cli/main.py::_apply_profile_override` (**:595**): resolves the profile and
  writes `HERMES_HOME` **before any other Hermes module is imported** → `get_hermes_home()` scopes
  everything (config, `.env`, `state.db`, cron, logs, skills).
- Paths: `_get_profiles_root()` (**hermes_cli/profiles.py:283**, HOME-anchored),
  `get_profile_dir(name)` (**:433**) → `<root>/profiles/<name>/`; `resolve_profile_env` (**:2443**).
  Default root: `~/.hermes` (macOS/Linux), `%LOCALAPPDATA%/hermes` (Windows).
- Each profile is a **complete island**: own `state.db`, `config.yaml`, `.env`, `SOUL.md`, skills,
  cron store, gateway, logs; no live config inheritance; `--clone` copies at creation minus messaging
  channels (`--clone-channels` opt-in). "Liveness" = identity marker file
  (`config.yaml/.env/SOUL.md/profile.yaml/auth.json/state.db`) and not tombstoned.
- Subprocess rule: any child acting for a profile must receive its `HERMES_HOME` explicitly
  (`served_profile_child_env(target_home=…)` in `tools/environments/local.py`) — dropping it silently
  falls back to the default profile (HX002 class of bugs). Changing `HOME` is not a profile selector.
- Multiplexing (`gateway.multiplex_profiles`, defaults on): one gateway process serves default +
  every live `profiles/*`; each served home has its own authority/state.db; session key namespace =
  profile name. `hermes -p x gateway stop` on a served secondary refuses (exit 78) under multiplex.

---

## AISHA integration notes

### Exact headless command

```bash
# One-shot, stdout = final answer only, machine-readable spend report:
HERMES_HOME=/path/to/profilehome \
hermes -z "$PROMPT" \
  --provider custom --model my-model \
  -t terminal,file,web,skills \
  --usage-file "$OUT_DIR/usage.json" \
  > "$OUT_DIR/answer.txt" 2> "$OUT_DIR/stderr.log"
echo "exit=$?"   # 0 ok · 1 empty answer · 2 failed/partial/usage · 130 interrupted
```
- `--base-url http://127.0.0.1:8000/v1` for a custom OpenAI-compatible endpoint (with
  `--provider custom`); `HERMES_INFERENCE_MODEL` as `-m` alternative.
- For streaming/richer events use `hermes chat -q "$PROMPT" --format stream-json` (JSONL) instead.
- Set `HERMES_HOME` (or `-p profile`) to sandbox AISHA's state away from a user's real `~/.hermes`.

### Config keys to pre-seed

- `config.yaml` (non-secret): `model.{provider,base_url,model,api_mode}`; named `providers.<id>.{base_url,
  key_env,api_mode,extra_headers,extra_body,request_timeout_seconds}`; `agent.max_turns`;
  `tools.<platform>.enabled/disabled`; `compression.*`; `delegation.*`; `cron.*`; `gateway.*`;
  `skills.external_dirs`; `terminal.cwd`; `approvals` / `command_allowlist`. Reference:
  `cli-config.yaml.example` (`_config_version: 51`).
- `.env` (**secrets only**): provider API keys (`NVIDIA_API_KEY`, `OPENROUTER_API_KEY`, …), platform
  bot tokens. Never put behaviour flags here.
- Per-run overrides avoid config mutation: `-m`, `--provider`, `--toolsets`, `HERMES_INFERENCE_MODEL`.

### Output parsing strategy

1. **Trust the exit code first** (0/1/2/130), then `--usage-file`:
   `completed|failed|partial|interrupted`, `turn_exit_reason`, token/cost totals,
   `total_including_auxiliary.estimated_cost_usd` for billing.
2. stdout of `-z` is plain final text — capture with `subprocess.run(..., capture_output=True)` and
   decode stdout as the answer; stderr should be empty on success (warnings only).
3. For tool-level telemetry, don't parse `-z` stdout — use `chat --format stream-json` JSONL events
   or read the persisted session (`state.db`, `source='oneshot'`).
4. Do not key success on non-empty stdout (`1` = answered nothing; `2` = failed even with text).

### Pitfalls

- **Gateway spawn**: `hermes -z` connects to the profile's gateway daemon and *starts one if absent*
  (`gateway_client.py:288`, `idle_exit=True`). First call pays daemon boot latency; runs in restricted
  sandboxes may fail — pre-warm with `hermes gateway ensure --json --timeout 60` or expect
  `GatewayUnavailableError`.
- **Auto-approval**: one-shot turns bypass dangerous-command approvals (`HERMES_YOLO_MODE=1`,
  `HERMES_ACCEPT_HOOKS=1`) — the model can run `rm -rf`-class commands unattended; constrain with
  `-t` toolsets / `terminal` backend (docker) / `security` config.
- `--provider` is free-form (config-defined names valid) but the model must match the endpoint;
  provider resolution failures fall back through the 9-rung ladder — pin both `--provider` and `-m`.
- Exit-code semantics differ between `-z` and `chat -q/-Q` (documented above) — pick one entry point
  per pipeline and stick to its contract.
- One-shot runs are footprint-capped (`skill_manage` absent, `oneshot_max_children=2`) and delegate
  children **join** rather than background — expect different behavior than interactive sessions.
- Profile state leaks: always export `HERMES_HOME` into subprocesses (profiles are islands; dropping
  the var silently targets the default profile).
- Session writes are gateway-owned; opening `state.db` for writes from a parallel process fights the
  1s-timeout writer (`session_persistence_failed:locked`) — read-only queries are fine (WAL).
- Prompt-caching invariant: injected context mid-run rides user/tool messages; never try to mutate
  the system prompt between turns of a session you extend.
