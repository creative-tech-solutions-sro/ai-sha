# Odysseus (branch `dev`) — Phase 0 reverse-engineering audit

Read-only study of the clone at `D:\Tools\AISHA\study\odysseus`. Line refs are for this checkout.
Stack: **FastAPI monolith** (`app.py`, ~1 440 lines) + SQLAlchemy/SQLite (`core/`) + vanilla-JS SPA (`static/`).
The "brain" is one gigantic module `src/agent_loop.py` (**1.8 MB**); routes live in `routes/`, glue in `src/`.
No OpenAI-compatible server is exposed *by Odysseus itself* — it is an OpenAI-*client* (talks to `/v1/chat/completions` of configured endpoints).

---

## 1. Launch & ports

| Entry | Behavior |
|---|---|
| `app.py:1433-1439` `python app.py` | `uvicorn.run(app, host=$APP_BIND or 127.0.0.1, port=$APP_PORT or **7011**)` |
| `launcher.py:134-149` (PyInstaller/portable) | same defaults (`APP_PORT` 7011, `APP_BIND` 127.0.0.1), adds splash + tray |
| `python -m uvicorn app:app` | what `launch-windows.ps1:173` runs |
| `docker-compose.yml:14` | host `${APP_BIND:-127.0.0.1}:${APP_PORT:-7011}` → container **7000** (container listens on 7000) |
| `launch-windows.ps1:16-19` | **`-Port` defaults to 7000** (not 7011!) and sets `env:APP_PORT=$Port` (line 169) |

- `app.py:16-17`: on Windows forces `WindowsProactorEventLoopPolicy` (subprocess tools need Proactor).
- `app.py:50`: loads `.env` with `utf-8-sig` (BOM-tolerant).
- Data dir: `src/constants.py:56` `DATA_DIR = $ODYSSEUS_DATA_DIR` or `<repo>/data/` — holds `app.db`, `auth.json`, `sessions.json`, uploads, `skills/`, `user_prefs.json`, `logs/`.
- DB: `DATABASE_URL` default `sqlite:///./data/app.db`.

### Native Windows start (AISHA recipe)
```powershell
cd <odysseus>
powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1 -Port 7011 -BindHost 127.0.0.1
# internally: py -3.13|-3.12|-3.11 -> venv -> pip install -r requirements.txt -> setup.py -> uvicorn
```
`setup.py` (`create_default_admin`, lines 90-125): priority `ODYSSEUS_ADMIN_USER`+`ODYSSEUS_ADMIN_PASSWORD` env → interactive prompt (TTY only) → **random `secrets.token_urlsafe(18)` printed to stdout**. Non-interactive without env ⇒ capture the printed password. `ODYSSEUS_SKIP_ADMIN_PROMPT=1` forces the random path.

### Env vars (`.env.example`, docker-compose.yml:32-73)
`AUTH_ENABLED` (default true; auth only disabled when literally `"false"` — `src/owner_identity.py:17-19`), `LOCALHOST_BYPASS` (default false; loopback direct-connect requests skip auth — `app.py:262-264,403-409`), `ALLOWED_ORIGINS` (CORS, default `http://localhost,http://127.0.0.1`), `SECURE_COOKIES`, `ODYSSEUS_ADMIN_USER/PASSWORD`, `ODYSSEUS_INTERNAL_TOKEN`, `REQUEST_HARD_TIMEOUT` (45 s default), `LLM_HOST(S)`, `OPENAI_API_KEY`, `OLLAMA_BASE_URL`, `LM_STUDIO_URL`, `SEARXNG_INSTANCE`, `CHROMADB_HOST/PORT`, `EMBEDDING_URL/MODEL/API_KEY`, `DATABASE_URL`, `ODYSSEUS_DATA_DIR`, `ODYSSEUS_WORKSPACE_DEFAULT`, `ODYSSEUS_INPROCESS_POLLERS/TASKS`, upload caps (`ODYSSEUS_CHAT_UPLOAD_MAX_BYTES` 10 MB…).

### Health endpoints (auth-exempt)
- `GET /api/health` (`app.py:1001`) → `{"status":"healthy","timestamp":"<iso>"}`
- `GET /api/ready` (`app.py:1033`) → 200 or **503**, body `{"ready":bool,"version":...,"checks":{"database":{"ok":true},"data_dir":{...},"local_first":{...}},"timestamp":...}` (`src/readiness.py:91-94`)
- `GET /api/version` → `{"version","build","source_commit"}`; `GET /api/runtime` → docker/Ollama reachability info.

---

## 2. HTTP API (backbone adapter surface)

### 2.1 Authentication

Middleware order (`app.py:139-254,367-488`): CORS → GZip (excludes `text/event-stream`) → SecurityHeaders (CSP, X-Frame-Options) → request-timeout → activity/slow-log → **AuthMiddleware** (outermost per-path auth).

AuthMiddleware decision order (`app.py:367-486`):
1. Real CORS preflight (`OPTIONS` + `Access-Control-Request-Method`) → pass.
2. Exempt paths (`app.py:267-292`): `/api/auth/{setup,signup,login,logout,status,features,settings,integrations/presets}`, `/api/health`, `/api/version`, `/login`, `/static/*`, `/api/tasks/{id}/webhook/{token}`.
3. `X-Odysseus-Internal-Token` == process token (`core/middleware.py:20-21`) **and** trusted loopback → in-process impersonation (`X-Odysseus-Owner` sets `request.state.current_user`).
4. `LOCALHOST_BYPASS` + trusted loopback (no `x-forwarded-*`/`cf-*` headers) → pass.
5. **Bearer API token**: `Authorization: Bearer ody_…` (`ody_` + urlsafe-32; prefix = first 8 chars, bcrypt-checked against `api_tokens` table with in-memory prefix cache, `app.py:419-471`). Sets `current_user="api"`, `api_token_owner`, `api_token_scopes`. → this is the integration credential.
6. Cookie `odysseus_session` (`routes/auth_routes.py:92`) → username on `request.state.current_user`.
7. Else: 401 JSON for `/api/*`, **302 → /login** for page routes.

Token/cookie minting:
```http
POST /api/auth/login          # auth_routes.py:186-216 (15 req/min per IP)
{"username":"admin","password":"…","remember":true}
→ 200 {"ok":true,"username":"admin"} + Set-Cookie: odysseus_session=<token>; HttpOnly; SameSite=Lax; Path=/
# TOTP enabled → {"ok":false,"requires_totp":true,"username":"…"} then resend with "totp_code"
```
`GET /api/auth/status` → `{"configured":true,"authenticated":true,"username":"admin","is_admin":true,"privileges":{...},"signup_enabled":false}`.

API tokens (admin-only minting, `routes/api_token_routes.py:79-153`):
```http
POST /api/tokens        # multipart/form-data: name="aisha", scopes="chat" | profile="chat"
→ {"id":"1a2b3c4d","name":"aisha","owner":"admin","token":"ody_<43 chars>","token_prefix":"ody_xxxx","scopes":["chat"]}
```
Scopes: `chat, todos:read/write, documents:read/write, email:read/draft/send, calendar:read/write, memory:read/write, cookbook:read/launch` (`api_token_routes.py:15-36`). **Raw token shown once**; stored bcrypt-hashed. `PATCH/DELETE /api/tokens/{id}`, `GET /api/tokens/profiles`.
Bearer callers are *delegated credentials* (`src/auth_helpers.py:65-79`): data ownership resolves to the minting owner (`effective_user`), but admin gates and dangerous options (`skip_validation`, `api_key` on session create — `session_routes.py:283-296`) are refused with 403.
Routers `chat/session/history` carry router-level `Depends(require_chat_api_token_scope)` (`chat_routes.py:2245`, `session_routes.py:247`, `history_routes.py:255`) → bearer tokens **must carry scope `chat`** else 403.

### 2.2 Chat

**A) `POST /api/chat` — blocking, JSON, NO tools** (`chat_routes.py:2251-2463`)
```jsonc
// request (src/request_models.py:7-16)
{"message":"hi","session":"<uuid>","attachments":[],"use_web":false,"use_research":false,
 "time_filter":null,"preset_id":null,"selected_endpoint_id":null,"reasoning_effort":null}
// response
{"response":"…","requested_model":"…","model":"…",
 "requested_endpoint_id":null,"requested_endpoint_label":null,"endpoint_id":"…","endpoint_label":"…"}
```
Runs `llm_call_async_with_route_fallback` (plain completion with memory/preset/RAG context) — no agent loop.

**B) `POST /api/chat_stream` — SSE, THE main endpoint** (`chat_routes.py:2468-5003`)
Body: **`multipart/form-data` (frontend sends `FormData`, `static/js/chat.js:2848-2853`) — or `application/x-www-form-urlencoded`**. Do NOT send JSON: `message`/`session` are read only from `await request.form()` (2485-2487); only *some* fields fall back to a parsed JSON body (`allow_bash`, `allow_web_search`, `plan_mode`, `reasoning_effort`, `selected_endpoint_id`, `approved_plan`, `client_runtime_context` — lines 2500-2565).
Key form fields: `message`, `session` (uuid), `mode` = `chat`|`agent`, `use_web`, `use_research`, `allow_bash`, `allow_web_search`, `plan_mode`, `temperature` (0-2), `thinking_mode` (on/off), `reasoning_effort`, `preset_id`, `selected_endpoint_id`, `workspace`/`cwd`, `incognito`, `tool_approval_id`+`tool_approval_decision`, `attachments`, `selected_note_ids`.
Response: `200 text/event-stream`, headers `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`, and `X-Odysseus-Run-Id` when the run is detached (survives client disconnect; reconnect `GET /api/chat/resume/{sid}`, stop via `POST /api/chat/stop/{sid}` with `X-Odysseus-Run-Id`, poll `GET /api/chat/stream_status/{sid}` — 5009-5060).
Event grammar (`src/agent_loop.py:21077-21084` + chat_routes yields):
```
data: {"delta":"Hello"}                 # text token (also {"delta":…,"thinking":true} reasoning)
data: {"type":"turn_mode","mode":"agent","auto_escalated":false}
data: {"type":"tool_start","tool":"bash","content":{…}}
data: {"type":"tool_output","tool":"bash","data":{…}}   (+ tool_progress/tool_approval_resolved)
data: {"type":"message_saved","id":"<msg-id>"}          # assistant msg persisted
data: {"type":"web_sources","data":[…]} / {"type":"rag_sources"…} / {"type":"memories_used"…}
data: {"type":"metrics","data":{"total_time":…, "total_tokens":…, …}}
data: {"type":"final_response","content":"…"}           # some non-streaming shortcuts
data: [DONE]
```
Errors mid-stream: `event: error\ndata: {"error":"…","status":500}` (`chat_routes.py:5210`).

**C) `POST /api/v1/chat` — blocking JSON, token-only, simplest for a backbone** (`routes/webhook/webhook_routes.py:237-393`)
```jsonc
// requires Authorization: Bearer ody_… with scope "chat" (403 otherwise); cookies rejected
{"message":"hello","session":"<optional-existing-uuid>","model":"<optional>",
 "api_key":"<optional-direct-provider-key>","base_url":"<optional>","provider":"<optional>"}
// → {"response":"…","session_id":"<uuid, create it once then reuse>","model":"…"}
```
Session resume is ownership-checked against the token owner. `api_key` path creates an ad-hoc "API Chat" session; otherwise falls back to the owner's first configured `ModelEndpoint`. **Plain `llm_call_async` — no tools, no memory, no web.**

### 2.3 Sessions & history
- `GET /api/sessions` (`session_routes.py:387-518`) → `[{"id","name","model","endpoint_url","endpoint_id","endpoint_name","rag","archived","folder","cwd","total_tokens","total_cost_usd","is_important","created_at","updated_at","last_message_at","has_documents","has_images","mode","thinking_mode","message_count"}]` (non-archived, owner-scoped, system/hidden names filtered).
- `POST /api/session` (`session_routes.py:520-659`) — **multipart form**: `name`, `endpoint_url`, `model`, `rag`, `skip_validation`, `api_key`, `endpoint_id`, `cwd` → `{"id","name","model","rag","archived","cwd"}`. Model is validated by probing `GET {endpoint}/v1/models` unless `skip_validation=true` (**forbidden for bearer tokens**); bearer tokens must pass a registered `endpoint_id` (raw `endpoint_url` is 403 for non-admins, 265-296).
- `PATCH /api/session/{sid}` (name/model/rag/folder…), `POST /api/session/{sid}/archive|unarchive|compact`, `DELETE /api/session/{sid}`, `GET /api/session/{sid}/export`, `POST /api/sessions/auto-sort`.
- `GET /api/history/{sid}?limit=100&offset=0` (`history_routes.py:293-341`) → `{"history":[{"role":"user","content":"…","metadata":{…}}],"model","endpoint_url","endpoint_id","name","offset","limit","total","has_more_before","has_more_after"}`; without params returns the full hydrated history. Also `POST /api/session/{sid}/message|delete-messages|edit-message|fork|truncate|compact`.

### 2.4 Models / endpoints (provider config surface)
`routes/model_routes.py` (prefix `/api`, 1489):
- `GET /api/models` (1746; per-owner scoped, 30 s cache) → `{"hosts":[],"items":[{"host":"custom","url":"<chat_url>","models":["…"],"models_display":["…"],"models_extra":[…],"endpoint_id":"<id>","endpoint_name":"…","category":…,"endpoint_kind":…,"model_type":"llm"}]}` — **bearer-token-safe** way to discover `endpoint_id` + model ids.
- `GET /api/model-endpoints` (2071, **`require_admin` — cookie admin only**) → rich rows (`base_url`, `has_key`, `models`, `pinned_models`, `supports_tools`, `status`…).
- `POST /api/model-endpoints` (2133, admin; multipart: `name, base_url, api_key, model_type=llm, endpoint_kind, supports_tools, pinned_models, shared, skip_probe`), `PATCH/DELETE /api/model-endpoints/{id}`, `/probe`, `/{id}/models`, `GET /api/default-chat`, `GET/POST /api/tools`, `GET /api/providers`, `GET /api/discover` (LAN scan of Ollama/LM Studio ports).

### 2.5 Route-prefix inventory (routers registered in `app.py:682-929`)
`/api/auth`, `/api/uploads`, `/api/…sessions|session|chat|chat_stream|history…`, `/api/memory`, `/api/skills`, `/api/research`, `/api/search`, `/api/presets`, `/api/diagnostics`, `/api/cleanup`, `/api/personal`, `/api/embeddings`, `/api/models|model-endpoints`, copilot + chatgpt-subscription device flows, `/api/tts`, `/api/stt`, `/api/documents`, `/api/signature`, `/api/gallery`, `/api/editor-drafts`, `/api/tasks`, `/api/assistant`, `/api/calendar`, `/api/shell`, `/api/cookbook`, `/api/workspace`, `/api/hwfit`, `/api/compare`, `/api/prefs`, `/api/backup`, `/api/mcp`, `/api/webhooks` (+`/api/v1/chat`), `/api/tokens`, `/api/notes`, `/api/email`, `/api/codex`, `/api/claude`, `/api/vault`, `/api/contacts`, `/api/companion`. Page routes `/`, `/notes`, `/calendar`, `/cookbook`, `/email`, `/memory`, `/gallery`, `/tasks`, `/library` all serve the SPA (`app.py:933-990`).

---

## 3. `core/database.py` (136 KB) — tables & migrations

SQLAlchemy ORM, `init_db()` at 2348: `Base.metadata.create_all()` **plus ~50 idempotent `_migrate_add_*` helpers that run `ALTER TABLE … ADD COLUMN` on every boot** (no Alembic; additive-only, `PRAGMA table_info`-guarded; e.g. 944-2893). SQLite file is chmod 0600 on POSIX (2355-2389).

| Table (line) | Purpose — key columns |
|---|---|
| `sessions` (182) | chat session: `id, name, endpoint_url, model, owner, rag, archived, thinking_mode, temperature_override, max_tokens_override, folder, cwd, endpoint_id, headers(JSON), last_message_at, is_important, message_count, total_input/output_tokens, total_cost_usd, mode('agent'|'chat'|'research'), crew_member_id` |
| `chat_messages` (282) | `id, session_id(FK CASCADE), role, content, metadata(JSON text), timestamp` |
| `background_tool_jobs` (308) | durable background tool runs + one-shot chat delivery |
| `documents` (324) / `document_versions` (357) | living AI-editable docs (`current_content`, `is_active`, `tidy_verdict`) |
| `gallery_albums` (372)/`gallery_images` (385) | image gallery (+`caption`) |
| `email_accounts` (436)/`email_account_owner_locks` (482) | IMAP/SMTP+OAuth accounts (`smtp_security`, app passwords encrypted) |
| `model_endpoints` (561) | **provider registry**: `id, name, base_url, api_key, owner, is_enabled, model_type, endpoint_kind, supports_tools, model_tool_modes, cached_models, pinned_models, hidden_models, provider_auth_id, refresh_*` |
| `provider_auth_sessions` (600) | OAuth'd provider logins (GitHub Copilot / ChatGPT sub) |
| `mcp_servers` (614) | MCP registration: `transport, command, args, env, url, is_enabled, oauth_config, disabled_tools, oauth_tokens` |
| `comparisons` (631), `signatures` (665), `api_tokens` (678: `id, owner, name, token_hash(bcrypt), token_prefix, scopes, is_active, last_used_at`), `webhooks` (692), `user_tools`/`user_tool_data` (707/732) | misc app state |
| `crew_members` (750), `scheduled_tasks` (774: cron jobs, `webhook_token`, `request_authority_json`, `crew_member_id`), `task_runs` (855), `notification_logs` (878) | automation |
| `editor_drafts` (827), `memories` (898), `notes` (2066: tasks/todos + `sort_order, repeat, agent_session_id`), `calendars` (2097), `calendar_events` (2115: `remote_href/etag`, `caldav_sync_pending`, `origin`), `email_calendar_invitations` (2155), `caldav_deleted_events` (2170), `integrations` (2184) | workspace features |

---

## 4. `core/session_manager.py` + `core/models.py` — session model & lifecycle

- `Session` dataclass (`core/models.py:97-220`): `id, name, endpoint_url, model, rag, archived, headers{Authorization/x-api-key…}, history[ChatMessage], owner, message_count, thinking_mode, temperature/max_tokens overrides, cwd, endpoint_id`. `.history` is authoritative; `add_message()` appends **and** persists per-message via the singleton manager (`_persist_message`).
- `SessionManager` (`core/session_manager.py:65`): boots with **metadata only for the 100 most-recent non-archived sessions** (`load_sessions`, 86-131); messages hydrated lazily in `get_session` (437). Writes go straight to the `sessions`/`chat_messages` tables; `save_sessions()` is a compatibility no-op-ish flush. `create_session` (559) makes a UUID row; `delete/archive/mark_important/truncate/replace_messages` mirror the HTTP routes. Global singleton accessor in `core/models.py:22-38`.
- Session→LLM context: `Session.get_context_messages()` (`models.py:164-212`) filters `metadata.source=="slash"` chatter, injects background-job results, and replays the last stopped thinking message as `reasoning_content`.

---

## 5. Agent execution path (chat request → model → tools)

```
POST /api/chat_stream (routes/chat_routes.py:2468)
  └─ owner/privilege/endpoint checks, tool_policy, workspace vetting (2551)
  └─ build_chat_context() → preset, attachments, RAG, memory injection (2329)
  ├─ mode=chat  → stream_llm_with_fallback(...)            (chat_routes.py:4190; src/llm_core.py 222 KB: OpenAI-compat client, retries, route fallback)
  └─ mode=agent → _stream_agent_with_execution_bridge(...) (chat_routes.py:4612)
       └─ src/agent_loop.stream_agent_loop (agent_loop.py:21029) — the agentic core:
            builds tool schemas (src/tool_schemas.py 155 KB, tool_index.py),
            streams completions from sess.endpoint_url, parses tool blocks
            (src/tool_parsing.py 95 KB), executes each via
            src/tool_execution.execute_tool_block (tool_execution.py:1625) which
              · enforces RequestAuthority / turn-contract / tool-policy / exact-approval
              · confines paths to the workspace (vet_workspace, path_confinement)
              · dispatches to src/agent_tools/*  filesystem|subprocess(bash)|web|media|document|session|admin
              · routes mcp__<server>__<tool> to src/mcp_manager.McpManager.call_tool
              · can bridge execution to a client (external_execution_bridge, chat_routes.py:807)
            loops until final answer; emits SSE deltas/tool events; memory
            extraction + skill capture run post-response.
```
- **Shell**: `services/shell/service.py` + HTTP `POST /api/shell/exec` and `/api/shell/stream` (SSE) (`routes/shell_routes.py:1191-1211`); bash discovered via Git-Bash on Windows.
- **Skills**: built-ins are `resources/skills/<category>/<name>/SKILL.md` (agent, communication, dev, general, media, research); user skills live in `data/skills/<name>/SKILL.md` (`services/memory/skills.py:84-90`), API `/api/skills` (list/index/builtin/add/invoke/audit — `routes/skills_routes.py:290+`), injected into the prompt when `skill_injection_enabled`.
- **Approvals/authority**: `src/tool_approvals.py`, `src/agent_runtime/authority.py` — agent tool calls can pause and require `tool_approval_id/decision` on the next `chat_stream` call.

---

## 6. Providers / model endpoints

- Config is **UI/API, not env**: rows in `model_endpoints` (table §3). `POST /api/model-endpoints` (admin) takes any **OpenAI-compatible `base_url`** (e.g. `https://integrate.api.nvidia.com/v1`, `http://host:8000/v1`) + `api_key`; Odysseus appends `/chat/completions` and `/models` (`src/endpoint_resolver.py: build_chat_url/normalize_base/build_headers`; Anthropic gets `x-api-key` + version header, `tests/test_endpoint_registered_authority` etc.). **Custom OpenAI-compatible endpoints such as Nvidia NIM are first-class.**
- Env conveniences: `LLM_HOST`/`LLM_HOSTS` (LAN scan discovery incl. Ollama 11434), `OLLAMA_BASE_URL`, `LM_STUDIO_URL`, `OPENAI_API_KEY` (only for the OpenAI provider preset), `LLM_CA_BUNDLE` for private CAs.
- "Cookbook" (`routes/cookbook_routes.py`, 264 KB) launches *local* serving engines (vLLM, llama.cpp, MLX) inside/outside Docker on 127.0.0.1 ports and auto-registers them as endpoints (probes `/v1/models`).
- Per-session endpoint binding: `sessions.endpoint_url` + `sessions.endpoint_id` + persisted auth `headers`; foreground model fallback chains via `src/foreground_model_routing.py`.

---

## 7. Integrations & workspace features (config surface + API)

- **Generic integrations** (`src/integrations.py`, presets at 30-146): Miniflux, Gitea, Linkding, Home Assistant, ntfy, Discord webhook, Vaultwarden, FreshRSS — stored in `integrations` table, CRUD at `/api/auth/integrations` (`auth_routes.py:871-913`, incl. `/test`).
- **Email** (`routes/email/email_routes.py`, prefix `/api/email`): `/accounts` CRUD + `/accounts/test` (7223-7616), `/list` (2779), `/search` (3384), `/send` (5998), Gmail OAuth `/oauth/google/authorize|callback` (7639-7663, needs `GOOGLE_OAUTH_CLIENT_ID/SECRET`). IMAP/SMTP accounts in `email_accounts`; in-process pollers gated by `ODYSSEUS_INPROCESS_POLLERS`. Scopes `email:read|draft|send` on tokens.
- **Calendar** (`routes/calendar_routes.py`, `/api/calendar`): `/calendars` CRUD (1253,1532), `/events` CRUD (1276-1487) + CalDAV sync/writeback (`src/caldav_sync.py`, `caldav_writeback.py`; `calendars.caldav_base_url`, `calendar_events.remote_href/etag/caldav_sync_pending`). Scopes `calendar:read|write`.
- **Notes/Tasks**: `/api/notes` (note_routes.py:589; todos with repeat/reminders), `/api/tasks` (task_routes.py:308; cron `scheduled_tasks` + `POST /api/tasks/{id}/webhook/{token}` auth-exempt triggers) — scopes `todos:read|write`.
- **Search**: SearXNG — env `SEARXNG_INSTANCE` (compose pins `http://searxng:8080`, bundled service pinned image, docker-compose.yml:124-177); providers/fallbacks (`services/search/providers.py` — Brave etc.); API `GET /api/search/config`, `POST /api/search`, `POST /api/search/query`, `GET /api/search/providers` (`routes/search/search_routes.py:143-188`).
- **Memory**: `/api/memory` (facts + vector store via ChromaDB/fastembed), auto-extracted post-chat; scopes `memory:read|write`.
- **Webhooks out**: `webhook_manager` fires `session.created` / `chat.completed` etc. to registered URLs (`/api/webhooks` CRUD, 71-170) — a possible push channel to AISHA.

---

## 8. Frontend

- **No framework, no build step**: vanilla ES modules in `static/js/**` (chat.js 410 KB, app.js 205 KB, feature dirs), single `static/index.html` SPA (251 KB) + `static/login.html`; `frontend/modules.json` maps `frontend/src` modules → deployment copies (`scripts/build_frontend.py` copies, never runs at startup).
- Served by FastAPI: `/static/*` with revalidation `no-cache` (`app.py:497-513`), SPA shell at `/` and deep links (`/notes`, `/calendar`, …). CSP nonce injected per request (`serve_html_with_nonce`); CSP allows `'self'` + inline styles + jsdelivr CDN.
- **Theming** is CSS custom properties: `static/css/00-tokens.css` … `17-*.css`; built-in theme presets in `static/js/theme.js`, per-user blob persisted in `data/user_prefs.json` (see `scripts/odysseus-theme`), server mirror `src/theme_palette.py`, prefs API `/api/prefs/{key}`.
- **Embedding**: default security headers send `X-Frame-Options: DENY` and `frame-ancestors 'none'` for the app shell (`core/middleware.py:115-150`) → the UI **cannot be iframed** into AISHA without patching; use the HTTP API instead. Re-theming/branding is feasible (CSS vars) but it is not an embeddable widget.

---

## 9. MCP

- **Bundled stdio servers** (`mcp_servers/`): `email_server.py` (203 KB), `memory_server.py`, `rag_server.py`, `image_gen_server.py` — spawned by `src/builtin_mcp.py` + `src/mcp_manager.py` (147-763: connect stdio/sse/**streamable-http**, OAuth, tool call with reconnect).
- **Registration API** (`routes/mcp/mcp_routes.py`, admin-only): `POST /api/mcp/servers` (170-304) multipart: `name`, `transport`=`stdio|sse|http`, `command`, `args` (JSON array), `env` (JSON object), `url`, `oauth_config`/`oauth_file`; returns `{id, connected, status, tool_count, needs_oauth, auth_url}`. Also `GET/PATCH/DELETE /api/mcp/servers[/{id}]`, `/tools`, `/{id}/tools` (enable/disable per tool), OAuth `/authorize|/callback|/exchange`. Servers persist in `mcp_servers` table and connect at boot (`connect_all_enabled`).
- Tool exposure to the model: flattened OpenAI function schemas `get_all_openai_schemas()` (688), qualified names `mcp__<server>__<tool>` dispatched in `tool_execution._call_mcp_tool` (1424).

---

## AISHA adapter contract (Odysseus-as-backbone)

### 0. Launch/connect
1. Preferred: connect to an already-running instance at `http://127.0.0.1:7011` (or `APP_PORT`; **7000 if launched via `launch-windows.ps1` defaults or inside Docker from the container's perspective**). Probe `GET /api/health` (200) then `GET /api/ready` (must be 200).
2. If AISHA owns the process on Windows: `Popen([venv_python, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "7011"], cwd=repo)` with `APP_PORT=7011` env (internal URL builders read `APP_PORT`, default 7011 — `src/constants.py:200`), wait for `/api/health`. One instance only (single-process SQLite convention, `app.py:113-115`).
3. Never bind `0.0.0.0` unless intentional; `LOCALHOST_BYPASS=true` is the dev shortcut (loopback-only, and only if no `x-forwarded-*`/`cf-*` headers are present — `app.py:346-365,408`).

### 1. Authenticate
- **Token route (recommended)**: have an admin mint a token once (UI: Settings → API tokens, or `POST /api/tokens` with a cookie session), scope `chat`. AISHA then sends `Authorization: Bearer ody_…` on every call. No cookie jar needed; token never expires (revocable), actions attribute to the minting user.
- **Cookie route**: `POST /api/auth/login` `{"username","password","remember":true}` → store `odysseus_session` cookie (HttpOnly) and replay it. Handle `requires_totp`. If `GET /api/auth/status` says `configured:false`, first run is `POST /api/auth/setup` `{"username","password"}` (or pre-seed `ODYSSEUS_ADMIN_USER/PASSWORD` before first boot).
- Scope enforcement: chat/session/history routers need scope `chat`; a wrong-scope token yields 403 `API token missing required scope`.

### 2. Create/find a chat session
```http
GET  /api/models                        # Bearer ody_… → {"items":[{"endpoint_id":…,"endpoint_name":…,"models":[…]}]}
GET  /api/sessions                      # Bearer ody_… → [{id, name, model, endpoint_id, …}]
POST /api/session                       # multipart/form-data
     name=AISHA Backbone
     endpoint_id=<endpoint_id from GET /api/models>   # bearer tokens MUST use endpoint_id
     model=<model id from the same items[].models>    # optional; auto-picked if blank
→ 200 {"id":"<uuid>","name":…,"model":…,"rag":false,"archived":false,"cwd":null}
```
Requires ≥1 configured `ModelEndpoint` (admin adds it via `POST /api/model-endpoints` with `base_url` + `api_key`; OpenAI-compatible endpoints like Nvidia NIM work; `GET /api/model-endpoints` itself is admin-cookie-only, so use `/api/models`). Bearer tokens cannot pass `skip_validation`/`api_key`/raw `endpoint_url` (403). Cache the `session_id`; sessions are durable.

### 3. Send a prompt & read the response
Blocking, simplest (no tools):
```http
POST /api/v1/chat        Bearer ody_…, Content-Type: application/json
{"message":"summarize my inbox","session":"<uuid>"}
→ {"response":"…","session_id":"<uuid>","model":"…"}
```
Streaming (full agent, tools, web, memory) — **form-encoded**, SSE out:
```python
import httpx
async with httpx.AsyncClient(base_url="http://127.0.0.1:7011", timeout=None) as c:
    async with c.stream("POST", "/api/chat_stream",
        headers={"Authorization": f"Bearer {TOKEN}"},
        data={"message": prompt, "session": sid, "mode": "agent",   # or "chat"
              "allow_web_search": "true", "allow_bash": "false"}) as r:
        run_id = r.headers.get("X-Odysseus-Run-Id")
        text = ""
        async for line in r.aiter_lines():
            if not line.startswith("data: "): continue
            payload = line[6:]
            if payload == "[DONE]": break
            ev = json.loads(payload)
            if "delta" in ev and not ev.get("thinking"): text += ev["delta"]
            elif ev.get("type") in ("tool_start","tool_output"): ...  # progress
            elif ev.get("type") == "metrics": ...                    # usage/cost
```
Stop a running turn: `POST /api/chat/stop/{sid}` with header `X-Odysseus-Run-Id`. If the HTTP stream dropped, the run may still be alive: `GET /api/chat/stream_status/{sid}` then `GET /api/chat/resume/{sid}` (SSE again). Retrieve transcripts via `GET /api/history/{sid}`.

### 4. List sessions / messages
`GET /api/sessions` (§2.3) for the list; `GET /api/history/{sid}?limit=100&offset=0` returns `{history:[{role,content,metadata}], model, endpoint_url, total, has_more_*}`. Delete/rename via `DELETE /api/session/{sid}`, `PATCH /api/session/{sid}`.

### Pitfalls
1. **Port drift**: docker-compose host 7011 → container 7000; `launch-windows.ps1` defaults 7000; `APP_PORT` env is what internal URL builders assume (default 7011). Always confirm with `/api/health` on the actual port.
2. **Content-type on `/api/chat_stream`**: must be form-data/urlencoded; a JSON-only body loses `message`/`session`. JSON fallback exists only for a few toggle fields.
3. **Auth 401 vs redirect**: unauthenticated `/api/*` → 401 JSON; page routes → 302 to `/login`. Never follow redirects blindly.
4. **Bearer prefix**: middleware matches literally `Authorization: Bearer ody_`; other schemes (Basic, JWT) are rejected.
5. **CORS**: default allowed origins are localhost only (`ALLOWED_ORIGINS`). AISHA served from a non-listed origin in a browser context will fail preflight; server-to-server (Python) calls are unaffected. Preflights are auth-exempt.
6. **Localhost bypass is trust-on-direct-connect**: any request with `x-forwarded-for`/`cf-connecting-ip`/etc. is NOT loopback even from 127.0.0.1 (proxy-aware). Don't put Odysseus behind a tunnel without real auth.
7. **UI can't be iframed** (`X-Frame-Options: DENY`); treat it as API-only backbone. GZip never compresses SSE, but a 45 s global request timeout applies to non-streaming routes (`REQUEST_HARD_TIMEOUT`, exempt list `app.py:183-194`).
8. **Delegated-credential limits**: token callers can't register raw endpoints, skip validation, or hit admin routes even if the owner is admin; agent shell/authority does not inherit owner admin rights.
9. **Detached agent runs** survive client disconnect — a "closed stream" is not a cancelled run; always call `/api/chat/stop/{sid}`.
10. **`/api/v1/chat` bypasses the agent** (plain completion) — great for cheap backbone Q&A, but no tools/memory/web; use `/api/chat_stream` for full Odysseus capability.
11. **SQLite concurrency**: single-process convention; do not run multiple uvicorn workers against one `data/app.db` (rotating log + WAL warnings, `app.py:113-115`).
