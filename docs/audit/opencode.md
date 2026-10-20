# OpenCode v2 HTTP surface — audit for the AISHA adapter

Source: read-only study copy `D:\Tools\AISHA\study\opencode`, branch `dev`.
Spec of record: `packages/protocol/openapi.json` (139 endpoints, regenerated 2026-09-13), served live at `GET /openapi.json` (`packages/server/src/routes.ts:178`).

## 0. The single most important finding: the brief's API is v1 and does not exist

The task brief names `/session/:id/message`, `prompt_async`, `/global/health`, `/instance/dispose`, `GET /experimental/tool/ids`, `PUT /auth/:id`, `GET /config/providers`, a `{response, remember}` permission body, and a `parts[]` prompt body. **None of these exist in the `dev` branch source.** They are documented only in the stale docs page `packages/web/src/content/docs/server.mdx` (e.g. `/global/health` at line 94, `/instance/dispose` at 121, `/config/providers` at 131, `/session/:id/abort` at 159). No legacy router is compiled; the only pre-v2 shim is `V1Migration.layer` (`packages/server/src/routes.ts:190`), a data migration, not an HTTP surface.

The current API is the `/api/...` surface. Every path below is quoted from `packages/protocol/src/groups/*.ts` and confirmed in `openapi.json`.

| Brief (v1, stale) | Actual v2 (`dev`) |
|---|---|
| `GET /global/health` | `GET /api/info` (503 starting / 500 failed / 200 ready) |
| `POST /session/:id/message` | `POST /api/session/:sessionID/prompt` — returns an inbox item, not the turn |
| `prompt_async` flag | No flag; prompt is always async. Block with `POST /api/experimental/session/:sessionID/wait` |
| `parts[]` body, per-message `model`/`agent` | `{text, files?, agents?, skills?}`; model/agent are **session-level** |
| `POST /session/:id/abort` | `POST /api/session/:sessionID/interrupt` |
| `GET /experimental/tool/ids` | No endpoint. Built-in tool ids are compile-time constants (see §5) |
| `PUT /auth/:id` | `POST /api/credential` + `/api/credential/{id}/activate` |
| `GET /config/providers` | `GET /api/provider`, `GET /api/model`, `GET /api/model/default` |
| permission `{response, remember}` | `{decision: "once"\|"always"\|"reject", message?}` |
| `message.updated`, `message.part.*` events | Explicitly excluded from the public v2 manifest (`packages/schema/AGENTS.md`, "Keep clearly V1-only events … out") |

## 1. Server lifecycle

`opencode serve` is defined at `packages/cli/src/commands/commands.ts:550`: flags `--hostname`, `--port`, `--cors` (repeatable), `--service`, `--stdio`. `--service` and `--stdio` are mutually exclusive (`packages/cli/src/handlers/serve.ts:9`).

- **Hostname** defaults to `127.0.0.1`; **port** defaults to unset (`packages/cli/src/server-process.ts:71-72`).
- With no `--port`, the server probes upward from **4096** until bind succeeds (`packages/server/src/process.ts:142-149`): `next(4096)`, on `EADDRINUSE` retries `port+1` up to 65535.
- **Password is always required** (`server-process.ts:96`, `if (!password) return fail`):
  1. env `OPENCODE_PASSWORD`, legacy `OPENCODE_SERVER_PASSWORD` (`packages/cli/src/env.ts:10-13`) — this is the env the CLI also injects when spawning servers for clients;
  2. otherwise random `randomBytes(32).toString("base64url")` (`server-process.ts:92-95`).
- **Foreground (`default` mode)** prints to stdout (`server-process.ts:206-207`):
  ```
  server listening on http://127.0.0.1:<port>
  server password <pw>        # only when the password was NOT taken from env
  ```
- **`--stdio` mode** (`server-process.ts:86-89, 206`) deletes both password env vars from the child's environment *before* tool execution, then prints exactly one JSON line: `{"url":"http://127.0.0.1:<port>"}`. It exits when stdin closes (`waitForStdinClose`, line 231). This is the cleanest machine interface: no password scraping, no env leakage into agent tools.
- **`--service` mode** registers a background service with a fixed port from `ServiceConfig`, and handles `EADDRINUSE` by polling an incumbent for 15 s (`server-process.ts:163-186`).
- **Shutdown:** there is no `/instance/dispose`. Terminate the process (SIGINT/SIGTERM/kill) or run `opencode service stop` for a managed service. `POST /api/location/reload` rebuilds every loaded location and cancels pending permission/form requests.

## 2. Transport, auth, health

- **Auth** (`packages/server/src/middleware/authorization.ts:32-39, 58-62`): HTTP Basic, username **`opencode`** (hardcoded at `packages/server/src/process.ts:181`) and the password. Alternative: `?auth_token=<base64("opencode:<pw>")>` query parameter (useful for SSE/WebSocket where headers are awkward).
- 401 body: `{"_tag":"UnauthorizedError","message":"Authentication required"}`, plus `www-authenticate: Basic realm="Secure Area"` for non-browser clients (no `sec-fetch-mode` header, or `sec-fetch-mode: navigate`) (`authorization.ts:41-56`). A fetch from a browser gets 401 **without** the challenge so no native credential prompt appears.
- Ticketed PTY connects and pairing links skip Basic auth (`authorization.ts:82-91`) — not needed for AISHA.
- **Health** — `GET /api/info`:
  - `200` ready, `503` starting/stopping (with `retry-after: 1`), `500` failed (`packages/server/src/process.ts:188-217`, `handlers/server.ts:17-27`).
  - Body (`ServerInfo` in openapi.json):
    ```json
    {"version":"1.x.y","pid":12345,"urls":["http://127.0.0.1:4096"],"paths":{"tmp":"C:\\..."},"capabilities":{"persistentPty":true}}
    ```
  - Before ready, only `/api/info` is served; every other route returns the unavailable shape (`process.ts:188-200`).
- **OpenAPI spec:** `GET /openapi.json` (mounted at `routes.ts:178`).

## 3. Session lifecycle

All session endpoints live in `packages/protocol/src/groups/session.ts`. `sessionID` values are strings prefixed `ses_`.

- `POST /api/session` (line 156) — create. Body: `{id?, parentID?, title?, agent?, model?, location?, metadata?, permissions?}`. Response `{data: Session.Info}`. Omitting `location` uses the server's `process.cwd()`.
- `Session.Info` (`packages/schema/src/session.ts:32-60`): `{id, parentID?, fork?, projectID, agent?, model?, cost, tokens, outcome?("succeeded"|"failed"|"interrupted"), time:{created,updated,idle?,viewed?,archived?}, title?, location, subpath?, metadata?, permissions?, revert?}`.
- `GET /api/session/:sessionID` (line 223) · `DELETE` (236, deletes children too) · `GET /api/session` (list, cursor-paginated) · `GET /api/session/active` (211, foreground drains owned by this process).
- `POST /api/session/:sessionID/agent` (266) `{agent}` → 204. `POST /api/session/:sessionID/model` (282) `{model}` → 204. **Model and agent are session-scoped, not per-message.**
- `POST /api/session/:sessionID/fork` (249) `{before?}` · `POST /api/session/:sessionID/move` (321) `{directory, delivery?}`.
- **Location** (`packages/schema/src/location.ts:9-16`): `{directory: <absolute path>}` (plus an internal `workspaceID` stripped from the public shape). For location-scoped *non-session* endpoints the query parameter is deepObject style: `?location[directory]=D%3A%5Cproj` (`packages/protocol/src/groups/location.ts:14-27`). Session endpoints derive their location from the stored session — no query needed (`packages/server/src/middleware/session-location.ts:22-28`).

## 4. The prompt round-trip

### 4.1 Admission

`POST /api/session/:sessionID/prompt` (`protocol/src/groups/session.ts:335-355`):

```json
{
  "text": "fix the failing test",
  "files":   [{"uri": "file:///D:/proj/a.py", "name": "a.py"}],
  "agents":  [{"id": "build"}],
  "skills":  [{"id": "pytest"}],
  "metadata": {"trace": "…"},
  "delivery": "steer",
  "resume": true
}
```

- Required: `text` only. `delivery` is `"steer"` (default, injects at next step boundary) or `"queue"` (waits for idle). `resume: false` = admit to the durable inbox **without** waking the agent loop (`session.ts:352`).
- There is **no** `parts[]`, no per-message `model`/`agent`/`system`, no `noReply`.
- Response `200` (`Session.Inbox.User`, `packages/schema/src/session-inbox.ts:59`):

```json
{
  "data": {
    "id": "msg_0ar7k…",
    "sessionID": "ses_0ar7j…",
    "time": {"created": 1760912345678},
    "type": "user",
    "payload": {"text": "fix the failing test"},
    "delivery": "steer"
  }
}
```

**This is admission, not the model turn.** The agent loop starts asynchronously; `Session.prompt` publishes `session.inbox.enqueued` and schedules a wake (`core/src/session/session.ts:272`, repo `AGENTS.md` §Session Core). Re-sending with the same `id` is idempotent.

### 4.2 Blocking completion

`POST /api/experimental/session/:sessionID/wait` (line 459) → **204 No Content** when the agent loop is idle. It resolves `awaitIdle` (`core/src/session/run-coordinator.ts:166-171`), which awaits the execution's `done` deferred and re-checks for successor runs. Errors: `SessionNotFoundError`, `ServiceUnavailableError` (no body payload).

**Critical hang semantics:** a pending permission request blocks *inside* the execution (the tool's `Permission.ask` awaits a `Deferred`, `core/src/permission.ts:251`), so the session is **not** idle and `wait` **will not return** until AISHA replies to the permission or interrupts. The blocking driver must therefore run `wait` concurrently with a `permission.asked` watcher (see §7). AISHA should always call `interrupt` before giving up on a `wait` call.

### 4.3 Reading the transcript

`GET /api/session/:sessionID/message` (in `protocol/src/groups/message.ts:70`):
query `?limit=<1..200>&order=asc|desc&cursor=<opaque>&type=<message-type>`; response `{data: PublicSessionMessage[], cursor:{previous?, next?}}`. Do not combine `cursor` with `order`; repeat the `type` filter when paging.

Message types (closed set, `message.ts:9-21`): `agent-switched`, `model-switched`, `location-switched`, `user`, `synthetic`, `system`, `skill`, `shell`, `assistant`, `compaction`, `idle`.

`Assistant` (`packages/schema/src/session-message.ts:215-240`) carries `content: Content[]` where each item is tagged:

```json
{
  "id": "msg_…", "type": "assistant", "agent": "build", "model": "anthropic/claude-sonnet-4-5",
  "content": [
    {"type": "text", "text": "Running the test…"},
    {"type": "reasoning", "text": "…"},
    {"type": "tool", "id": "toolu_…", "name": "shell",
     "state": {"status": "completed", "input": {"command": "bun test"},
               "content": [{"type": "text", "text": "3 passed"}]},
     "time": {"created": 1, "ran": 2, "completed": 3}}
  ],
  "finish": "stop", "cost": {"USD": "0.012"}, "tokens": {"input": {"total": 1000}, "output": {"total": 200}},
  "time": {"created": 1, "streamed": 2, "completed": 3}
}
```

Tool state machine (`session-message.ts:129-161`): `streaming` (raw input string) → `running` (parsed input + metadata) → `completed` (non-empty `content[]`) | `error` (`error` + optional partial `content`).

`idle` message (`session-message.ts:290-296`) carries `outcome: "succeeded" | "failed" | "interrupted"` — this is the reliable terminal marker for a turn.

Also useful: `GET /api/session/:sessionID/context` (active messages after last compaction), `GET /api/session/:sessionID/diff` (per-file diffs for the turn), `GET /api/experimental/session/:sessionID/export`.

## 5. Events (SSE)

`GET /api/event` (`protocol/src/groups/event.ts:44`, handler `packages/server/src/handlers/event.ts:8-36`):

- `content-type: text/event-stream`, `cache-control: no-cache, no-transform`, `x-accel-buffering: no`.
- First frame: an `server.connected` event. Then `data: <json>\n\n` frames; a `: heartbeat\n\n` comment every 15 s (`event.ts:21`).
- **Volatile by contract** ("a slow consumer overflows and fails the stream, and events during disconnection are missed" — `event.ts:51`). Subscriber queue capacity 4096; on overflow the *entire stream fails* (`packages/server/src/event-feed.ts:8, 63-68`). Reconnects start at "now".
- **Durable replay** (separate, reliable channel): `GET /api/experimental/session/:sessionID/log?after=<seq>&follow=true` (line 665) streams durable events after an exclusive per-session aggregate seq, then live. Every durable event carries `durable:{aggregateID, seq, version}` (`packages/schema/src/event.ts:34, 108-116`). Use this for exactly-once bookkeeping; use `/api/event` for low-latency UI.

Event envelope (`event.ts:67-78`): `{id:"evt_…", created:<ms>, type, data, location?, metadata?, durable?:{aggregateID,seq,version}}`.

Key events for AISHA (`packages/schema/src/session-event.ts`, full inventory at lines 663-715):

| Event | Durability | Payload highlights |
|---|---|---|
| `session.inbox.enqueued` / `delivered` / `cancelled` | durable | `{sessionID, inboxID, item?}` — admission/delivery of your prompt |
| `session.execution.started/succeeded/failed/interrupted` | durable | execution boundary; `failed` has `error`; `interrupted` has `reason: user\|shutdown\|superseded\|inactivity` |
| `session.step.started/streamed/ended/failed` | durable | one LLM call; `started` has `assistantMessageID, agent, model`; `ended` has `finish, cost, tokens, files?` |
| `session.text.started/delta/ended` | delta is **ephemeral** | streaming assistant text; `ended` has the full `text` |
| `session.reasoning.started/delta/ended` | delta ephemeral | same shape for thinking |
| `session.tool.input.started/delta/ended` | delta ephemeral | tool input streaming; `ended` has parsed `text` |
| `session.tool.called` | durable | `{id, name, input, executed}` |
| `session.tool.progress` | ephemeral | live metadata replacement |
| `session.tool.success/failed` | durable v2 | terminal tool result (`content[]` / `error`) |
| `session.retry.scheduled` | durable | `{assistantMessageID, attempt, at, error}` |
| `session.status` | ephemeral | `{sessionID, status:{type:"idle"\|"busy"\|"retry", attempt?, message?, next?, action?}}` (`packages/schema/src/session-status-event.ts:9-43`) |
| `session.idle` | ephemeral, **deprecated** | prefer `session.status` or the `idle` message |
| `permission.asked` / `permission.replied` | ephemeral | full `Permission.Request` / `{sessionID, requestID, reply}` (`packages/schema/src/permission.ts:45-53`) |
| `form.created/replied/cancelled` | — | interactive forms (websearch etc.) |
| `session.compaction.started/delta/ended/failed` | delta ephemeral | context compaction |
| `session.shell.started/ended` | durable | `POST /api/session/:id/shell` results |
| `session.created/renamed/agent.selected/model.selected/moved/forked/deleted` | durable | session metadata changes |
| `session.usage.updated` | ephemeral | `{sessionID, cost, tokens}` |
| `skill.updated` | ephemeral | skill registry changed |

**Not in the v2 public stream:** `message.updated`, `message.part.*` (v1-only, deliberately excluded). If AISHA was designed around part deltas, map `session.text.delta` → text-part delta, `session.tool.*` → tool-part updates.

The stream also multiplexes `rpc.*` plugin events (`event.ts:14-21`) and dozens of non-session events (location, provider, models.dev, plugin, pty, vcs, mcp, tui, …) — filter by `type` prefix and `data.sessionID`.

## 6. Permissions

Endpoints (`packages/protocol/src/groups/permission.ts`):

- `GET /api/permission/request?location[directory]=…` — pending requests for a location (line 29).
- `GET /api/session/:sessionID/permission` (113) — pending requests for a session. `GET …/permission/:requestID` (126).
- **`POST /api/session/:sessionID/permission/:requestID/reply`** (141) → **204**:

  ```json
  {"decision": "once", "message": "ok"}
  ```

  `decision` ∈ `"once" | "always" | "reject"` (`packages/schema/src/permission.ts:42`). `always` + request `save[]` persists a project-scoped saved rule (`core/src/permission.ts:303-310`).
- `POST /api/session/:sessionID/permission` (87) — create a request yourself; returns `{data:{id, effect}}` where `effect ∈ "allow"|"deny"|"ask"` (immediate evaluation).
- Saved rules CRUD: `GET /api/permission/saved`, `PATCH /api/permission/saved/:id`, `DELETE /api/permission/saved/:id`.

`Permission.Request` (`permission.ts:26-40`): `{id: "per_…", sessionID, action, resources[], save?, metadata?, source?:{type:"tool",messageID,id}, message?}`.

**Auto-approve headless:** supply a ruleset at session create (`POST /api/session` → `permissions`) or in config `permissions: [{action, resource, effect}]`. `evaluate()` uses last-match-wins, default `ask` (`core/src/permission.ts:87-97`, rules at 178). There are also `policies` (`provider.use | tool.use | integration.use`) and config-level defaults. AISHA's pragmatic default: set `effect: "allow"` for `tool.use`/`edit`/`shell` on trusted sessions, and run a live `permission.asked` watcher for everything else.

## 7. Tools, skills, agents

**Tools** — there is no tool-listing endpoint. Built-in ids are the exported `name` constants in `packages/core/src/tool/plugin/`:

`shell` (NOT `bash`), `read`, `write`, `edit`, `patch`, `grep`, `glob`, `webfetch`, `websearch`, `todowrite`, `question`, `skill`, `subagent`, plus the `opencode` codemode tool (`opencode.ts:106`) and MCP-namespaced tools (`mcp:<server>/<tool>`). Tool availability also depends on model capabilities and config `tools` toggles.

**Skills** — `GET /api/skill?location[directory]=…` (`protocol/src/groups/skill.ts:9`) → `{location, data: Skill.Info[]}` with `Skill.Info = {id, name, description?, autoinvoke?, path, content}` (`packages/schema/src/skill.ts:27-34`). `id` is the skill's parent directory name.

Discovery roots (`packages/core/src/config/plugin/skill.ts:86-104`): for every loaded config directory (`.opencode`, `~/.config/opencode`, `.claude` unless disabled) it adds both `skill/` and `skills/`; plus config `skills: [paths | https-urls]`. `SKILL.md` frontmatter (`config/plugin/skill-file.ts:13, 49-58`): `name`, `description`, `metadata` (supports `opencode/autoinvoke`), `disable-model-invocation`.

Activation in a session: `POST /api/experimental/session/:sessionID/skill {id, resume?}` (line 377) → 204, appends a `skill` message and resumes execution; or attach via the prompt body's `skills: [{id}]`.

**Agents** — `GET /api/agent`, `GET /api/agent/:agentID`. Default agent `build` (`packages/core/src/agent.ts:13`); built-ins `general` and `plan` exist as plugins. Defined via config `agents` record and `.opencode/agent/*.md`. Select at session create or `POST /api/session/:sessionID/agent`.

## 8. Providers, auth material, model selection

- `GET /api/provider?location[directory]=…` → `Provider.Info[]`; `GET /api/provider/{providerID}`.
- `GET /api/model` → all models (release-date ordered); `GET /api/model/default` → the fallback model (`protocol/src/groups/model.ts:10, 26`). Both take the location query.
- **Model ref format:** `provider/model` or `provider/model#variant` (`packages/schema/src/model.ts:27-42`, `Model.Ref.parse`).
- **Custom OpenAI-compatible provider** via `opencode.json` (`packages/schema/src/config/provider.ts:116-125`):

  ```json
  {
    "provider": {
      "myllm": {
        "npm": "@ai-sdk/openai-compatible",
        "options": {"baseURL": "https://llm.internal/v1", "apiKey": "{{env.MYLLM_KEY}}"},
        "models": {"big": {}, "small": {}}
      }
    }
  }
  ```

  The legacy `provider.<id>` shape is migrated on load to the current `providers.<id> = {package, settings, env, models}` schema (`core/src/config/normalize.ts:168, 575-597`). Either form works on `dev`.
- **Credentials** replace v1 `PUT /auth/:id`: `GET /api/credential` (lists secrets), `POST /api/credential`, `PATCH /api/credential/:id` (label only), `POST /api/credential/:id/activate`, `DELETE /api/credential/:id` (`protocol/src/groups/credential.ts`).
- `GET /api/config` returns the loaded config entries; `PATCH /api/experimental/config` patches global config (e.g. to flip provider settings without restarting).

## 9. SDK story

`packages/sdk` = `@opencode/client` (generated from the OpenAPI spec — repo `AGENTS.md`: "After changing the public Protocol or Server HttpApi, run `bun run generate` from `packages/client`") + core + server helpers. Generated clients live in `packages/client/src/{promise,effect}/generated/`.

**AISHA does not need the SDK.** Plain `httpx` against the spec at `/openapi.json` is fully sufficient and avoids a Bun/Node dependency: the surface is ~139 REST endpoints plus one SSE stream. If typed generation is wanted later, generate a Python client from the same `openapi.json`.

## 10. AISHA adapter contract (Python 3.12, httpx)

### 10.1 Spawn

```python
proc = await asyncio.create_subprocess_exec(
    "opencode", "serve", "--hostname", "127.0.0.1", "--port", str(port),   # port optional; probed from 4096
    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE, cwd=project_dir,
    env={**os.environ, "OPENCODE_PASSWORD": password},   # you choose it; else random + scraped from stdout
)
# foreground stdout lines: "server listening on http://…" then "server password <pw>" (only if env password was absent)
```

Prefer setting `OPENCODE_PASSWORD` yourself so nothing must be scraped. Alternative: `opencode serve --stdio` → first stdout line is exactly `{"url":"http://…:PORT"}` and the password env is scrubbed from the child before tools run (but then the password is unknown to you — so still set `OPENCODE_PASSWORD` *or* use `--stdio` and read the URL only, since the CLI injects credentials itself; for AISHA's own HTTP calls the explicit-env-foreground mode above is simplest). Never bind `0.0.0.0` unless intentionally exposing; there is no per-token ACL, only the single Basic password.

### 10.2 Health poll

```
GET /api/info   Authorization: Basic base64("opencode:<pw>")
→ 503 {"code":"service_starting"} + retry-after:1   → keep polling (1s)
→ 500                                 → crashed; read stderr, abort
→ 200 {"version":…,"pid":…,"urls":[…],"paths":{"tmp":…},"capabilities":{…}}  → ready
```

### 10.3 Create session

```
POST /api/session
{"agent":"build", "model":"anthropic/claude-sonnet-4-5", "location":{"directory":"D:/proj"}}
→ {"data":{"id":"ses_…","location":{"directory":"D:/proj"},"model":…,"agent":…, …}}
```

`location` omitted ⇒ server's `cwd`. Pin `model` and `agent` here; they are session-scoped (change later via `POST /api/session/:id/model` / `/agent`).

### 10.4 Prompt + wait (blocking variant)

```
POST /api/session/{sid}/prompt        {"text": "..."}          → 200 {"data":{...inbox item...}}
POST /api/experimental/session/{sid}/wait                       → 204 when idle
GET  /api/session/{sid}/message?order=asc&limit=200             → fold transcript, read `idle` outcome
```

Run the `wait` call with a timeout, and concurrently poll `GET /api/session/{sid}/permission` (or watch SSE) because **`wait` hangs while a permission is pending**. On timeout: `POST /api/session/{sid}/interrupt` then read the transcript.

### 10.5 Prompt + SSE (streaming variant)

```
GET /api/event            (SSE; open BEFORE prompting so no events are missed)
POST /api/session/{sid}/prompt {"text": "..."}
```

Filter frames by `data.sessionID == sid`. Recommended state machine:

```
session.inbox.enqueued/delivery → turn accepted
session.status{busy} / session.execution.started → running
session.text.delta        → append assistant text (ephemeral; final text from .ended)
session.reasoning.delta   → append reasoning
session.tool.input.delta  → tool input preview
session.tool.called       → tool started (name, input)
session.tool.progress     → live tool metadata
session.tool.success/failed → tool terminal
session.step.ended        → one LLM call finished (cost, tokens)
permission.asked          → auto-reply: POST …/permission/{requestID}/reply {"decision":"once"}
session.status{idle} / idle message {outcome} → turn finished (terminal marker)
session.execution.failed  → error (inspect `error` payload)
```

Ignore `: heartbeat` comment lines; they keep proxies from closing the idle stream. Handle stream failure (queue overflow, network) by reconnecting and reconciling via `GET /api/session/{sid}/message` + `GET /api/experimental/session/{sid}/log?after=<last_seq>`.

### 10.6 Interrupt and dispose

```
POST /api/session/{sid}/interrupt          → {"interrupted": true|false}
     ?resume=true                          → also resumes the agent loop afterwards
DELETE /api/session/{sid}                  → 204 (deletes children too)
```

`interrupted:false` means no active execution owned by this process (already idle) — not an error.

Dispose: `proc.terminate()` (SIGTERM) / `proc.kill()`, and `await proc.wait()`. For managed mode, `opencode service stop`. There is no HTTP dispose endpoint. For a fresh config state between runs, also `POST /api/location/reload`.

### 10.7 Pitfalls checklist

1. **Everything is `/api/...`.** v1 paths from the brief and from `server.mdx` return 404.
2. **Basic auth username is literally `opencode`.** 401 body is `{"_tag":"UnauthorizedError",...}` — check `_tag`, not `detail`.
3. `Content-Type: application/json` on all POSTs; missing it yields a schema error, not a friendly message.
4. **Prompt is always async.** The response is an inbox item (`Session.Inbox.User`), never the assistant reply. Never parse it as `{info, parts}`.
5. **Model/agent are session-level.** Changing model mid-session: `POST /api/session/{sid}/model`.
6. **`wait` blocks on pending permissions.** Pair it with a permission watcher; always `interrupt` before abandoning a `wait`.
7. **SSE is volatile** (4096-frame queue, whole-stream failure on overflow; events during disconnect are lost). Use the durable per-session log (`?after=seq`) for correctness-critical state.
8. **Heartbeat frames** (`: heartbeat`) every 15 s are comments, not events.
9. **Port auto-probes from 4096 upward** when `--port` is omitted — always pass an explicit port and parse it back if you didn't.
10. `--stdio` and `--service` are mutually exclusive; `--stdio` prints `{"url":…}` and exits on stdin close.
11. Tool id is `shell`, not `bash`; there is no tool-listing endpoint.
12. The spec at `/openapi.json` is authoritative and versioned with the binary — fetch it once at startup and pin AISHA's parser to it rather than hardcoding shapes.

## Appendix A — full endpoint inventory (139, grouped)

Verified against `packages/protocol/openapi.json` path list. Prefix `/api` everywhere.

**Server:** `GET /info` · `POST /pair` · `GET /connect/{code}` · `GET /openapi.json` · `GET /event` (SSE) · `GET/DELETE /tunnel` · `POST /instance/shutdown` (internal) · config reload.

**Session (core):** `POST /session` · `GET /session` (list) · `GET /session/active` · `GET|DELETE /session/{id}` · `PATCH /session/{id}` · `POST /session/{id}/agent` · `POST /session/{id}/model` · `POST /session/{id}/fork` · `POST /session/{id}/move` · `POST /session/{id}/prompt` · `POST /session/{id}/command` · `POST /session/{id}/synthetic` · `POST /session/{id}/shell` · `POST /session/{id}/compact` · `GET /session/{id}/context` · `GET /session/{id}/diff` · `GET /session/{id}/inbox` · `DELETE /session/{id}/inbox/{inboxID}` · `GET /session/{id}/message` · `GET /session/{id}/message/{messageID}` · `POST /session/{id}/interrupt` · `POST /session/{id}/generate` · `POST /session/{id}/background` · `GET /session/{id}/environment` · `POST /session/{id}/view` · revert (`/revert/stage`, `DELETE /revert`, `/revert/commit`).

**Session (experimental):** `POST /experimental/session/{id}/wait` · `GET /experimental/session/{id}/log` (SSE, durable) · `POST /experimental/session/{id}/skill` · `POST /experimental/session/{id}/compact` · `GET /experimental/session/{id}/export` · `POST /experimental/session/import` · `GET /experimental/session/stats` · instructions entries CRUD (`/instructions/entries[/{key}]`).

**Permission:** `GET /permission/request` · `GET /permission/saved` · `PATCH|DELETE /permission/saved/{id}` · `POST /session/{id}/permission` · `GET /session/{id}/permission` · `GET /session/{id}/permission/{requestID}` · `POST /session/{id}/permission/{requestID}/reply`.

**Form (interactive asks):** `GET /session/{id}/form` · `GET /session/{id}/form/{formID}` · `POST /session/{id}/form/{formID}/reply`.

**Catalogs:** `GET /agent` · `GET /agent/{agentID}` · `GET /model` · `GET /model/default` · `GET /provider` · `GET /provider/{providerID}` · `GET /skill` · `GET /config` · `PATCH /experimental/config` · `GET /location` · `POST /location/reload` · `GET|POST /credential` · `PATCH|DELETE /credential/{id}` · `POST /credential/{id}/activate` · websearch/voice/pty/mcp/vcs/worktree/project/plugin groups (not needed for the core adapter).

## Appendix B — error envelope

All HTTP errors are tagged structs serialized as JSON, same shape as the 401:

```json
{"_tag": "Session.NotFoundError", "message": "..."}
{"_tag": "Session.ConflictError", "message": "..."}          // e.g. duplicate inbox id reuse
{"_tag": "Session.InvalidRequestError", "message": "..."}
{"_tag": "Session.BusyError", "message": "..."}              // revert while running
{"_tag": "ServiceUnavailableError", "message": "..."}        // location/plugins not settled yet — retry
{"_tag": "InvalidCursorError", "message": "..."}
```

Tag names are defined in `packages/protocol/src/errors.ts`. AISHA should dispatch on `_tag`, surface `message` for diagnostics, and treat `ServiceUnavailableError` + 503 as retryable with backoff.

## Appendix C — worked blocking example (httpx)

```python
import base64, httpx

AUTH = base64.b64encode(b"opencode:" + PASSWORD.encode()).decode()
H = {"Authorization": f"Basic {AUTH}", "Content-Type": "application/json"}
BASE = f"http://127.0.0.1:{PORT}"

async def run_turn(client: httpx.AsyncClient, text: str) -> str:
    r = await client.post(f"{BASE}/api/session", headers=H,
                          json={"agent": "build", "model": MODEL,
                                "location": {"directory": PROJECT}})
    sid = r.json()["data"]["id"]

    r = await client.post(f"{BASE}/api/session/{sid}/prompt", headers=H,
                          json={"text": text})              # -> inbox item, NOT the reply
    assert r.status_code == 200 and r.json()["data"]["type"] == "user"

    while True:
        # wait can hang on a pending permission -> bounded wait + permission sweep
        w = await client.post(f"{BASE}/api/experimental/session/{sid}/wait",
                              headers=H, timeout=30)
        if w.status_code == 204:
            break
        if w.status_code != 408:                            # timeout is ours; anything else is fatal
            w.raise_for_status()
        pending = (await client.get(f"{BASE}/api/session/{sid}/permission", headers=H)).json()["data"]
        for req in pending:
            await client.post(f"{BASE}/api/session/{sid}/permission/{req['id']}/reply",
                              headers=H, json={"decision": "once"})

    msgs = (await client.get(f"{BASE}/api/session/{sid}/message", headers=H,
                             params={"order": "asc", "limit": "200"})).json()["data"]
    # fold: concatenate assistant content items with type == "text"; read the trailing
    # "idle" message for the outcome ("succeeded" | "failed" | "interrupted")
    return "".join(p["text"] for m in msgs if m["type"] == "assistant"
                   for p in m["content"] if p["type"] == "text")
```
