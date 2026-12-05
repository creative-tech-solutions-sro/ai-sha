"""AISHA desktop client — local web UI + JSON/SSE API server.

Zero new dependencies: a stdlib threading HTTP server bridged into a private
asyncio loop where the real AISHA machinery (AgentLoop, BotManager, cron,
backbones) runs. The UI is a self-contained single-page app served from
``assets/webui/``.

    aisha serve     # http://127.0.0.1:8756 + browser/app window
    aisha desktop   # chromeless desktop window (Edge --app mode on Windows)

API (JSON; CORS-open):
    GET  /api/state                 bots, models, providers, backbones, cron, tasks
    GET  /api/history?bot=<name>    last dm-session transcript for the UI
    POST /api/chat                  {prompt, bot?, model?, backbone?, auto_approve?} → SSE
    POST /api/approve               {id, allow}  → resolve a pending tool approval
    POST /api/bot/send              {to, text}   → blocking reply
    POST /api/cron                  {bot, schedule, prompt} → new job
    DELETE /api/cron/<id>
    POST /api/provider/test         {free_only}  → blocking health results
    POST /api/backbone/test         {}           → blocking health results
    POST /api/skill/approve|reject  {id}

Multi-device (bind non-loopback with ``--lan``):
    GET  /auth/connect/<code>       redeem a one-time pairing code (from `aisha pair`)
    POST /api/pair                  mint a fresh pairing code (loopback or token)
    GET  /api/devices               paired devices (token)
    DELETE /api/devices/<id>        revoke a device (token)
    all /api/*                      require X-Aisha-Token header when LAN-bound;
                                    loopback requests bypass auth

SSE frames carry ``data: {json}\\n\\n``; the stream always ends with
``{"type": "done"}``. Tool approvals surface as ``{"type":"approval"}`` frames
and block the turn until ``POST /api/approve`` resolves them (or auto-approve
is on).
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tomllib
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import __version__
from .auth import TokenStore, is_loopback
from .backbones.base import BackboneRequest
from .bots.manifest import DEFAULT_SOUL
from .core.model_router import classify as classify_prompt
from .core.prompt import DEFAULT_IDENTITY
from .core.events import (
    ErrorEvent,
    ModelComplete,
    RunFinished,
    RunStarted,
    StatusEvent,
    TextDelta,
    ThinkingEvent,
    ToolCallFinished,
    ToolCallStarted,
    UsageEvent,
)
from .tools.registry import ToolContext
from .core.ui import (DevPreviewManager, spin_up_dev_preview,
                      capture_visual_feedback, inject_visual_inspector_context,
                      render_task_dag_and_replay, get_dag,
                      get_preview_manager)
from .core.browser import attach_browser_engine, get_browser_engine

def _webui_assets() -> Path:
    """Locate the bundled web UI — works from source and from a PyInstaller exe."""
    import sys as _sys
    meipass = getattr(_sys, "_MEIPASS", None)
    if meipass:
        p = Path(meipass) / "aisha" / "assets" / "webui"
        if (p / "index.html").is_file():
            return p
    return Path(__file__).parent / "assets" / "webui"


ASSETS = _webui_assets()
# static brand assets — public even on LAN binds (a paired page's <img>/favicon
# requests don't carry the token query, so these must not 401). Values are the
# real file inside ASSETS; keys are the URL path. No traversal: fixed map only.
PUBLIC_ASSETS = {
    "/logo.png": ("logo.png", "image/png"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/asha_logo.png": ("logo.png", "image/png"),   # legacy name (cached HTML)
}
DEFAULT_PORT = 8756
MAX_BODY = 1 << 20              # 1 MiB request cap
APPROVAL_TIMEOUT = 180.0        # seconds a pending approval blocks a turn


def asyncio_run(coro):
    """Run an async coroutine from a sync context (best effort)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        # already inside an event loop — schedule a new thread loop
        import concurrent.futures

        def _run():
            return asyncio.run(coro)

        with concurrent.futures.ThreadPoolExecutor() as ex:
            return ex.submit(_run).result()
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def event_to_dict(ev: Any) -> dict[str, Any] | None:
    """Map an AISHA core event to the UI's JSON protocol (None = skip)."""
    if isinstance(ev, TextDelta):
        return {"type": "text", "text": ev.text}
    if isinstance(ev, ThinkingEvent):
        return {"type": "thinking", "text": ev.text, "done": bool(ev.done)}
    if isinstance(ev, StatusEvent):
        return {"type": "status", "message": ev.message}
    if isinstance(ev, ToolCallStarted):
        return {"type": "tool_start", "id": ev.id, "name": ev.name,
                "args": _safe(ev.arguments)}
    if isinstance(ev, ToolCallFinished):
        return {"type": "tool_end", "id": ev.id, "name": ev.name,
                "result": (ev.result or "")[:8000],
                "error": bool(ev.is_error), "denied": bool(ev.denied),
                "ms": ev.duration_ms}
    if isinstance(ev, UsageEvent):
        return {"type": "usage", "in": ev.usage.input_tokens,
                "out": ev.usage.output_tokens}
    if isinstance(ev, ErrorEvent):
        return {"type": "error", "message": ev.message}
    if isinstance(ev, RunFinished):
        return {"type": "finished", "reason": ev.reason}
    if isinstance(ev, RunStarted):
        return {"type": "run_start", "model": ev.model, "backbone": ev.backbone}
    if isinstance(ev, ModelComplete):
        return None
    return {"type": "raw", "kind": type(ev).__name__}


def _safe(obj: Any) -> Any:
    """JSON-safe projection (arguments blobs can hold odd values)."""
    try:
        json.dumps(obj)
        return obj
    except (TypeError, ValueError):
        return str(obj)


def _mask_key(key: str | None) -> str | None:
    """Never expose a full key over the wire — first4…last4 only."""
    if not key:
        return None
    if len(key) <= 10:
        return "•" * len(key)
    return f"{key[:4]}…{key[-4:]}"


_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
_MENTION_RE = re.compile(r"@([A-Za-z0-9_-]+)")


def _dump_toml(data: dict[str, Any]) -> str:
    """Minimal TOML writer for bot/group manifests (flat tables only)."""
    def val(v: Any) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, list):
            return "[" + ", ".join(val(x) for x in v) + "]"
        s = str(v).replace("\\", "\\\\").replace('"', '\\"')
        return f'"{s}"'

    lines: list[str] = []
    for k, v in data.items():
        if not isinstance(v, dict):
            lines.append(f"{k} = {val(v)}")
    for k, v in data.items():
        if isinstance(v, dict):
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"[{k}]")
            for kk, vv in v.items():
                lines.append(f"{kk} = {val(vv)}")
    return "\n".join(lines) + "\n"


def _groups_dir(app: Any) -> Path:
    return app.config.resolve(app.config.bots_dir).parent / "groups"


def read_groups(app: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    gdir = _groups_dir(app)
    if gdir.is_dir():
        for child in sorted(gdir.iterdir()):
            f = child / "group.toml"
            if not f.is_file():
                continue
            try:
                with f.open("rb") as fh:
                    d = tomllib.load(fh)
            except (OSError, tomllib.TOMLDecodeError):
                continue
            g = d.get("group", {})
            name = str(g.get("name") or child.name)
            out.append({
                "name": name,
                "display": str(g.get("display") or name),
                "description": str(g.get("description") or ""),
                "members": [str(m) for m in g.get("members", []) or []],
                "reply_mode": str(g.get("reply_mode") or "all"),
            })
    return out


def _write_group(app: Any, g: dict[str, Any]) -> None:
    gdir = _groups_dir(app) / g["name"]
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / "group.toml").write_text(_dump_toml({"group": {
        "name": g["name"],
        "display": g["display"],
        "description": g["description"],
        "members": g["members"],
        "reply_mode": g["reply_mode"],
    }}), encoding="utf-8")


def _find_edge() -> str | None:
    if sys.platform != "win32":
        return None
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env)
        if not base:
            continue
        cand = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if cand.is_file():
            return str(cand)
    return shutil.which("msedge")


def open_window(url: str, app_mode: bool = True) -> bool:
    """Open the client in a chromeless desktop window (Edge app mode)."""
    if app_mode:
        edge = _find_edge()
        if edge:
            try:
                subprocess.Popen([edge, f"--app={url}"],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return True
            except OSError:
                pass
    try:
        return bool(webbrowser.open(url))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# server
# ---------------------------------------------------------------------------

class WebUIServer:
    """Bridges the AISHA App to HTTP/SSE for the desktop UI."""

    def __init__(self, app: Any, host: str = "127.0.0.1",
                 port: int = DEFAULT_PORT, require_auth: bool = False):
        self.app = app
        self.host = host
        self.port = port
        self.require_auth = require_auth
        self.tokens = TokenStore(app.config.home / "devices.json")
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._httpd: ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._approvals: dict[str, dict[str, Any]] = {}
        self._index_html: str | None = None
        # in-memory usage ledger for the dashboard
        self._usage: dict[str, dict[str, int]] = {}
        self._usage_total = {"in": 0, "out": 0, "calls": 0}
        self._usage_lock = threading.Lock()
        # kanban board (tasks + artifacts)
        from .core.kanban import KanbanBoard
        self.kanban = KanbanBoard(
            Path(app.config.data_dir) / "kanban.json",
            root=Path(app.config.root))

    def pair_url(self, code: str) -> str:
        ip = self.host if self.host not in ("0.0.0.0", "::") else None
        if not ip:
            from .auth import lan_ip, preferred_lan_ip
            ip = preferred_lan_ip() or lan_ip() or "127.0.0.1"
        return f"http://{ip}:{self.port}/auth/connect/{code}"

    # -- lifecycle ------------------------------------------------------
    def start(self) -> str:
        """Bind + start the asyncio loop thread; returns the base URL."""
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._loop.run_forever, name="aisha-ui-loop", daemon=True)
        self._loop_thread.start()

        handler = _make_handler(self)
        self._httpd = ThreadingHTTPServer((self.host, self.port), handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._http_thread = threading.Thread(
            target=self._httpd.serve_forever, name="aisha-ui-http",
            daemon=True)
        self._http_thread.start()
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}"

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
            self._httpd = None
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._loop_thread:
                self._loop_thread.join(timeout=5)
            self._loop = None

    def serve_forever(self) -> None:
        """Block until interrupted (ctrl-c)."""
        try:
            while self._httpd is not None:
                import time
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass

    # -- async bridge ---------------------------------------------------
    def call(self, coro, timeout: float = 120.0):
        """Run a coroutine on the AISHA loop from an HTTP worker thread."""
        assert self._loop is not None, "server not started"
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    # -- approvals ------------------------------------------------------
    def _make_approve(self, emit, auto: bool):
        async def approve(tool: str, args: dict[str, Any]) -> bool:
            if auto:
                return True
            rid = uuid.uuid4().hex[:12]
            fut = self._loop.create_future()
            self._approvals[rid] = {"future": fut, "tool": tool,
                                    "args": _safe(args)}
            emit({"type": "approval", "id": rid, "tool": tool,
                  "args": _safe(args)})
            try:
                return bool(await asyncio.wait_for(fut, APPROVAL_TIMEOUT))
            except asyncio.TimeoutError:
                return False
            finally:
                self._approvals.pop(rid, None)
        return approve

    def resolve_approval(self, rid: str, allow: bool) -> bool:
        """Called from an HTTP worker thread."""
        rec = self._approvals.get(rid)
        if rec is None or rec["future"].done():
            return False

        def _set() -> None:
            if not rec["future"].done():
                rec["future"].set_result(bool(allow))

        if self._loop is not None:
            self._loop.call_soon_threadsafe(_set)
        return True

    # -- tool context ---------------------------------------------------
    def _tool_ctx(self, bot: str, thread: str, approve) -> ToolContext:
        from .hooks import tool_extras
        app = self.app
        return ToolContext(
            config=app.config, cwd=app.config.root, bot=bot, interactive=True,
            approve=approve, db=app.db, manager=app.manager, cron=app.cron,
            skills=app.skills, extra={"thread_id": thread,
                                      **tool_extras(app.config.root)},
        )

    # -- endpoints (coroutines run on the AISHA loop) -------------------
    async def ep_state(self) -> dict[str, Any]:
        app = self.app
        cfg = app.config
        providers = []
        for p in app.providers.enabled():
            disc = sum(1 for m in p.models if m.discovered)
            has_key = bool(p.key_present) and not p.local
            providers.append({
                "id": p.id, "name": p.name, "api": p.api, "free": p.free_tier,
                "key_env": "" if p.local else (p.api_key_env or ""),
                "key": has_key,
                "key_mask": _mask_key(p.api_key) if has_key else None,
                "models": len(p.models), "key_url": p.key_url or "",
                "local": bool(p.local), "discovered": disc,
            })
        models = [{"ref": f"{p.id}:{m.id}", "provider": p.id, "id": m.id,
                   "free": bool(m.free), "ctx": m.context,
                   "local": bool(p.local), "discovered": bool(m.discovered),
                   "installed": bool(m.installed),
                   "params": str(m.meta.get("params") or ""),
                   "family": str(m.meta.get("family") or "")}
                  for p, m in app.providers.list_models()]
        bots = []
        for info in app.manager.available():
            d = dict(info)
            bcfg = getattr(app.manager, "bots", {}).get(d.get("name", ""))
            if bcfg is not None:
                d.update({
                    "provider": bcfg.provider,
                    "model_id": bcfg.model,
                    "fallback": list(bcfg.fallback),
                    "prompt_file": bcfg.prompt_file,
                    "memory_scope": bcfg.memory_scope,
                    "allow_delegation": bcfg.allow_delegation,
                    "max_parallel": bcfg.max_parallel,
                    "tools_allow": bcfg.tools_allow or [],
                    "tools_deny": bcfg.tools_deny or [],
                    "source": bcfg.source or "",
                })
            bots.append(d)
        routes: dict[str, list[str]] = {}
        for task, bb in (cfg.router or {}).items():
            routes.setdefault(bb, []).append(task)
        harness_roots = cfg.harness or {}
        backbones = []
        for b in app.router().backbones.values():
            root = harness_roots.get(b.id, "")
            agents = 0
            if root:
                try:
                    from .core.harness_sync import discover_agents
                    agents = len(discover_agents(Path(root)))
                except Exception:  # noqa: BLE001
                    agents = 0
            row = {"id": b.id, "label": b.label,
                   "routes": routes.get(b.id, []),
                   "connected": bool(root),
                   "harness_path": root,
                   "agents": agents,
                   "remote_supported": hasattr(b, "remote_login"),
                   "remote": (b.remote_summary()
                              if hasattr(b, "remote_summary") else None)}
            if hasattr(b, "remote_profiles"):
                # remote harness profiles (admin dashboard) — cached 30 s so
                # polling /api/state doesn't hammer the remote box
                try:
                    row["remote_agents"] = len(await b.remote_profiles(
                        timeout=6.0, cache_ttl=30.0))
                except Exception:  # noqa: BLE001 — remote is optional
                    row["remote_agents"] = 0
            backbones.append(row)
        # Local providers never need a key — don't count them as credentials.
        keys = sum(1 for p in app.providers.enabled()
                   if p.key_present and not p.local)
        # cron jobs — enrich with the model-routing info the UI needs
        cron_out = []
        for job in app.cron.jobs():
            spec = (job.get("model") or "").strip()
            j = dict(job)
            j["model_spec"] = spec
            if spec in ("small", "medium", "large"):
                j["model_mode"] = spec
            elif spec:
                j["model_mode"] = "manual"
            else:
                j["model_mode"] = "auto"
            try:
                j["model_resolved"] = app.cron.resolve_model(job)
            except Exception:  # noqa: BLE001
                j["model_resolved"] = ""
            try:
                j["size"] = classify_prompt(str(job.get("prompt") or ""))
            except Exception:  # noqa: BLE001
                j["size"] = "medium"
            cron_out.append(j)
        return {
            "version": __version__,
            "root": str(cfg.root),
            "default_model": f"{cfg.default_provider}:{cfg.default_model}",
            "approval": cfg.approval.mode,
            "keys": keys,
            "providers": providers,
            "models": models,
            "bots": bots,
            "groups": read_groups(app),
            "cron": cron_out,
            "tasks": app.db.list_tasks(),
            "skills": [{"id": s.id, "scope": s.scope, "desc": s.summary()}
                       for s in app.skills.scan() if not s.draft],
            "drafts": [{"id": s.id, "desc": s.summary()}
                       for s in app.skills.drafts()],
            # per-bot skills synced from harnesses (bots/<name>/skills/*/)
            "bot_skills": self._scan_bot_skills(cfg),
            "backbones": backbones,
        }

    @staticmethod
    def _scan_bot_skills(cfg) -> dict[str, list[dict[str, str]]]:
        """Map bot name → its on-disk skills (bots/<name>/skills/<id>/SKILL.md)."""
        from .skills.loader import parse_frontmatter

        out: dict[str, list[dict[str, str]]] = {}
        bots_dir = cfg.resolve(cfg.bots_dir)
        try:
            if not bots_dir.is_dir():
                return out
            for bdir in sorted(bots_dir.iterdir()):
                sdir = bdir / "skills"
                if not bdir.is_dir() or not sdir.is_dir():
                    continue
                items: list[dict[str, str]] = []
                for smd in sorted(sdir.glob("*/SKILL.md")):
                    try:
                        meta, _ = parse_frontmatter(
                            smd.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        continue
                    items.append({
                        "id": str(meta.get("name") or smd.parent.name),
                        "desc": str(meta.get("description") or "").strip()[:200],
                    })
                if items:
                    out[bdir.name] = items
        except OSError:
            pass
        return out

    # -- local model discovery -------------------------------------------
    async def ep_discover_local(self) -> dict[str, Any]:
        """Probe local runtimes (Ollama) and merge discovered models."""
        summary = self.app.providers.discover_local(timeout=4.0)
        return {
            "discovered": summary,
            "local": self.app.providers.local_status(),
            "models": [{"ref": f"{p.id}:{m.id}", "provider": p.id,
                        "id": m.id, "free": bool(m.free), "ctx": m.context,
                        "local": bool(p.local), "discovered": bool(m.discovered),
                        "installed": bool(m.installed),
                        "params": str(m.meta.get("params") or ""),
                        "family": str(m.meta.get("family") or "")}
                       for p, m in self.app.providers.list_models()],
        }

    # -- dashboard -------------------------------------------------------
    def _record_usage(self, model: str, in_tok: int, out_tok: int) -> None:
        """Track token usage per model for the dashboard."""
        with self._usage_lock:
            row = self._usage.setdefault(model or "unknown",
                                         {"in": 0, "out": 0, "calls": 0})
            row["in"] += int(in_tok or 0)
            row["out"] += int(out_tok or 0)
            row["calls"] += 1
            self._usage_total["in"] += int(in_tok or 0)
            self._usage_total["out"] += int(out_tok or 0)
            self._usage_total["calls"] += 1

    def _dashboard_logs(self, limit: int = 80) -> list[dict[str, Any]]:
        """Tail the newest AISHA log files, newest first."""
        out: list[dict[str, Any]] = []
        log_dir = Path(self.app.config.data_dir)
        try:
            files = sorted(log_dir.glob("*.log"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            files = []
        for f in files[:3]:
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                level = "INFO"
                for lv in ("ERROR", "WARNING", "DEBUG", "CRITICAL"):
                    if lv in line.upper():
                        level = lv
                        break
                out.append({"file": f.name, "level": level, "line": line[:400]})
                if len(out) >= limit:
                    return out
        return out

    async def ep_dashboard(self) -> dict[str, Any]:
        """Comprehensive dashboard payload: usage, agents, cron, logs, messages."""
        app = self.app
        cfg = app.config

        # -- token + model usage -----------------------------------------
        with self._usage_lock:
            usage = {m: dict(v) for m, v in self._usage.items()}
            totals = dict(self._usage_total)
        model_usage = [
            {"model": m, "in": v["in"], "out": v["out"],
             "calls": v["calls"], "total": v["in"] + v["out"]}
            for m, v in sorted(usage.items(),
                               key=lambda kv: kv[1]["in"] + kv[1]["out"],
                               reverse=True)
        ]

        # -- agents -------------------------------------------------------
        agents = []
        for info in app.manager.available():
            d = dict(info)
            bcfg = getattr(app.manager, "bots", {}).get(d.get("name", ""))
            agents.append({
                "name": d.get("name", ""),
                "display": d.get("display") or d.get("name", ""),
                "description": d.get("description", "") or "",
                "model": (bcfg.model if bcfg else "") or "",
                "provider": (bcfg.provider if bcfg else "") or "",
                "skills": list(d.get("skills", []) or []),
                "source": (bcfg.source if bcfg else "") or "",
            })

        # -- cron jobs with next/last run + status ------------------------
        cron = []
        for job in app.cron.jobs():
            spec = (job.get("model") or "").strip()
            try:
                resolved = app.cron.resolve_model(job)
            except Exception:  # noqa: BLE001
                resolved = ""
            try:
                size = classify_prompt(str(job.get("prompt") or ""))
            except Exception:  # noqa: BLE001
                size = "medium"
            if spec in ("small", "medium", "large"):
                mode = spec
            elif spec:
                mode = "manual"
            else:
                mode = "auto"
            cron.append({
                "id": job.get("id", ""),
                "bot": job.get("bot", ""),
                "schedule": job.get("schedule", ""),
                "prompt": (job.get("prompt", "") or "")[:180],
                "deliver_to": job.get("deliver_to", "") or "",
                "next_run": job.get("next_run") or "",
                "last_run": job.get("last_run") or "",
                "enabled": bool(job.get("enabled", 1)),
                "model": resolved,
                "model_spec": spec,
                "model_mode": mode,
                "model_pinned": mode == "manual",
                "size": size,
                "last_status": job.get("last_status", "") or "",
                "last_result": (job.get("last_result", "") or "")[:400],
                "runs": int(job.get("runs", 0) or 0),
                "failures": int(job.get("failures", 0) or 0),
            })
        cron.sort(key=lambda j: (j["next_run"] == "", j["next_run"]))

        # -- tasks (finished / failed status) -----------------------------
        tasks = []
        for t in app.db.list_tasks(limit=100):
            tasks.append({
                "id": t.get("id", ""),
                "title": t.get("title", "") or t.get("prompt", "")[:80],
                "status": t.get("status", "") or "pending",
                "created_at": t.get("created_at", ""),
                "updated_at": t.get("updated_at", ""),
                "bot": t.get("bot", "") or "",
            })

        # -- last 5 chat messages ------------------------------------------
        messages: list[dict[str, Any]] = []
        try:
            rows = app.db.list_sessions(limit=10)
            for s in rows:
                sid = s["id"]
                hist = app.db.history(sid, limit=5)
                for m in reversed(hist):
                    messages.append({
                        "session": sid,
                        "bot": s.get("bot", "") or "",
                        "role": m.get("role", ""),
                        "content": (m.get("content", "") or "")[:300],
                        "created_at": m.get("created_at", "") or "",
                    })
                if len(messages) >= 5:
                    break
        except Exception:  # noqa: BLE001
            pass
        messages = messages[:5]

        return {
            "tokens": {
                "input": totals["in"], "output": totals["out"],
                "total": totals["in"] + totals["out"], "calls": totals["calls"],
            },
            "model_usage": model_usage,
            "agents": agents,
            "agent_count": len(agents),
            "cron": cron,
            "tasks": tasks,
            "task_counts": {
                "pending": sum(1 for t in tasks if t["status"] == "pending"),
                "running": sum(1 for t in tasks if t["status"] == "running"),
                "done": sum(1 for t in tasks
                            if t["status"] in ("done", "completed", "finished")),
                "failed": sum(1 for t in tasks
                              if t["status"] in ("failed", "error", "cancelled")),
            },
            "logs": self._dashboard_logs(),
            "messages": messages,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }

    # -- kanban board ----------------------------------------------------
    async def ep_kanban_board(self) -> dict[str, Any]:
        """Full Kanban board: columns + cards (tasks and artifacts)."""
        return self.kanban.board()

    async def ep_kanban_save(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create / update / move / delete a Kanban card."""
        action = str(body.get("action") or "create").strip().lower()
        card_id = str(body.get("id") or "").strip()
        try:
            if action == "create":
                if body.get("kind") == "artifact":
                    card = self.kanban.add_artifact(
                        title=str(body.get("title") or ""),
                        kind=str(body.get("artifact_kind") or "file"),
                        path=str(body.get("path") or ""),
                        url=str(body.get("url") or ""),
                        content=str(body.get("content") or ""),
                        description=str(body.get("description") or ""),
                        column=str(body.get("column") or "todo"),
                        tags=body.get("tags") or [])
                else:
                    card = self.kanban.add_task(
                        title=str(body.get("title") or ""),
                        description=str(body.get("description") or ""),
                        priority=str(body.get("priority") or "normal"),
                        model=str(body.get("model") or ""),
                        column=str(body.get("column") or "todo"),
                        tags=body.get("tags") or [])
            elif action == "update":
                card = self.kanban.update(
                    card_id, **{k: v for k, v in body.items()
                                if k not in ("action", "id", "kind")})
            elif action == "move":
                card = self.kanban.move(card_id, str(body.get("column") or ""))
            elif action == "delete":
                ok = self.kanban.delete(card_id)
                return {"ok": True, "deleted": ok, "board": self.kanban.board()}
            elif action == "clear":
                n = self.kanban.clear()
                return {"ok": True, "cleared": n, "board": self.kanban.board()}
            else:
                raise ValueError(f"unknown action '{action}'")
        except KeyError:
            return {"error": f"card '{card_id}' not found"}
        return {"ok": True, "card": card, "board": self.kanban.board()}

    async def ep_history(self, bot: str, group: str = "") -> dict[str, Any]:
        app = self.app
        if group:
            sid = app.db.get_or_create_session("", f"group:{group}")
        else:
            sid = app.db.get_or_create_session(bot, "dm")
        return {"messages": [{"role": m["role"], "content": m["content"],
                              "name": m.get("name")}
                             for m in app.db.history(sid)]}

    # -- sessions (browse back) ------------------------------------------
    def ep_sessions(self) -> dict[str, Any]:
        """List all chat sessions, newest first, with message counts."""
        app = self.app
        rows = app.db.list_sessions(limit=200)
        out = []
        for s in rows:
            sid = s["id"]
            out.append({
                "id": sid,
                "bot": s.get("bot") or "",
                "channel": s.get("channel") or "",
                "title": s.get("title") or "(untitled)",
                "created_at": s.get("created_at"),
                "updated_at": s.get("updated_at"),
                "message_count": app.db.message_count(sid),
            })
        return {"sessions": out}

    def ep_session_history(self, session_id: str) -> dict[str, Any]:
        """Return full history for a specific session id."""
        app = self.app
        msgs = app.db.history(session_id)
        return {"messages": [{"role": m["role"], "content": m["content"],
                              "name": m.get("name")}
                             for m in msgs],
                "session_id": session_id}

    def ep_session_title(self, session_id: str,
                         body: dict[str, Any]) -> dict[str, Any]:
        """Rename a session."""
        app = self.app
        title = str(body.get("title") or "").strip() or None
        app.db.touch_session(session_id, title=title)
        return {"ok": True, "id": session_id, "title": title}

    def ep_session_delete(self, session_id: str) -> dict[str, Any]:
        """Delete a session and all its messages. Idempotent — a ghost entry
        (row already gone) still returns ok with deleted=false so the UI can
        clean it up instead of erroring."""
        app = self.app
        existed = app.db.session_exists(session_id)
        app.db.delete_session(session_id)
        return {"ok": True, "id": session_id, "deleted": existed}

    async def ep_stream_chat(self, body: dict[str, Any], emit) -> None:
        app = self.app
        prompt = str(body.get("prompt") or "").strip()
        bot = str(body.get("bot") or "").lstrip("@")
        backbone = str(body.get("backbone") or "native")
        model = body.get("model") or None
        auto = bool(body.get("auto_approve"))
        thread = "dm"
        session_id = str(body.get("session_id") or "").strip() or None

        if not prompt:
            emit({"type": "error", "message": "empty prompt"})
            emit({"type": "done"})
            return

        # @file / @url context references (Hermes-style inline expansion)
        from .refs import expand_refs
        prompt, refs = await expand_refs(prompt, app.config.root)
        if refs:
            emit({"type": "status",
                  "message": f"attached {len(refs)} ref"
                             f"{'s' if len(refs) > 1 else ''}: "
                             + ", ".join(refs)})

        approve = self._make_approve(emit, auto)
        try:
            group = str(body.get("group") or "").strip().lstrip("@")
            if group:
                await self._stream_group(group, prompt, emit, approve, model)
                return
            ctx = self._tool_ctx(bot, thread, approve)
            # resolve / create the session for this turn
            if session_id:
                sid = session_id
            elif bot:
                sid = app.db.get_or_create_session(bot, "dm")
                if app.db.message_count(sid) == 0:
                    app.db.touch_session(sid, title=prompt[:60])
            elif backbone != "native":
                sid = app.db.get_or_create_session("", thread)
                if app.db.message_count(sid) == 0:
                    app.db.touch_session(sid, title=prompt[:60])
            else:
                sid = app.db.get_or_create_session("", thread)
                if app.db.message_count(sid) == 0:
                    app.db.touch_session(sid, title=prompt[:60])
            if bot:
                events = app.manager.run_turn(
                    bot, prompt, thread=thread, approve=approve,
                    interactive=True, model_ref=model, session_id=sid)
            elif backbone != "native":
                sid = app.db.get_or_create_session("", thread)
                events = app.router().stream(
                    BackboneRequest(
                        prompt=prompt, session_id=sid, model=model,
                        system=app.system_prompt(),
                        meta={"tool_ctx": ctx}),
                    hint=None if backbone == "auto" else backbone)
            else:
                events = app.loop.run(
                    session_id=sid, user_input=prompt,
                    system=app.system_prompt(), model_ref=model,
                    tool_ctx=ctx, backbone="native")
            used_model = model or ""
            async for ev in events:
                d = event_to_dict(ev)
                if d:
                    if d.get("type") == "run_start":
                        used_model = d.get("model") or used_model
                    elif d.get("type") == "usage":
                        self._record_usage(used_model,
                                           d.get("in", 0), d.get("out", 0))
                    emit(d)
        except Exception as exc:  # noqa: BLE001
            emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            emit({"type": "done"})

    # -- groups -----------------------------------------------------------
    async def _stream_group(self, name: str, prompt: str, emit, approve,
                            model) -> None:
        """One group message: route to mentioned members (or reply_mode)."""
        app = self.app
        groups = {g["name"]: g for g in read_groups(app)}
        g = groups.get(name)
        if g is None:
            raise ValueError(f"unknown group '{name}'")
        bots = getattr(app.manager, "bots", {})
        members = [m for m in g["members"] if m in bots]
        if not members:
            raise ValueError(f"group '{name}' has no loaded bots")
        mentioned = [t for t in dict.fromkeys(_MENTION_RE.findall(prompt))
                     if t in members]
        mode = g["reply_mode"]
        if mentioned:
            targets = mentioned
        elif mode == "mention":
            emit({"type": "status",
                  "message": "no @mention — try "
                             + ", ".join("@" + m for m in members)})
            return
        elif mode == "moderator":
            targets = members[:1]
        else:
            targets = members

        sid = app.db.get_or_create_session("", f"group:{name}")
        app.db.add_message(sid, "user", prompt)
        emit({"type": "group_targets", "group": name, "targets": targets})
        for botname in targets:
            emit({"type": "bot_start", "bot": botname})
            parts: list[str] = []
            events = app.manager.run_turn(
                botname, prompt, thread=f"group:{name}", approve=approve,
                interactive=True, model_ref=model, persist=False)
            try:
                async for ev in events:
                    d = event_to_dict(ev)
                    if not d:
                        continue
                    if d.get("type") == "text":
                        parts.append(d.get("text", ""))
                    d["bot"] = botname
                    emit(d)
            except Exception as exc:  # noqa: BLE001
                emit({"type": "error",
                      "message": f"@{botname}: {type(exc).__name__}: {exc}",
                      "bot": botname})
            text = "".join(parts).strip()
            if text:
                app.db.add_message(sid, "assistant", text, name=botname)
            emit({"type": "bot_end", "bot": botname, "text": bool(text)})

    # -- bot builder --------------------------------------------------------
    @staticmethod
    def _bot_toml_body(body: dict[str, Any], name: str,
                       existing: dict[str, Any] | None) -> dict[str, Any]:
        data: dict[str, Any] = dict(existing) if existing else {}

        b = dict(data.get("bot") or {})
        b["name"] = name
        b["display"] = str(body.get("display") or name)
        b["description"] = str(body.get("description") or "")
        if not existing:
            b.setdefault("master_prompt", "SOUL.md")
            b.setdefault("enabled", True)
        data["bot"] = b

        m = dict(data.get("model") or {})
        m["provider"] = str(body.get("provider") or "")
        m["model"] = str(body.get("model") or "")
        if not existing and body.get("fallback"):
            m["fallback"] = [str(x) for x in body["fallback"]]
        data["model"] = m

        if "skills" in body:
            s = dict(data.get("skills") or {})
            s["global"] = [str(x) for x in (body.get("skills") or [])]
            data["skills"] = s

        msg = dict(data.get("messaging") or {})
        if "max_hops" in body:
            hops = int(body.get("max_hops") or 4)
            if not 0 <= hops <= 8:
                raise ValueError("max_hops must be 0-8")
            msg["max_hops"] = hops
        if "allow_delegation" in body:
            msg["allow_delegation"] = bool(body.get("allow_delegation"))
        if not existing:
            msg.setdefault("allow_from", [])
            msg.setdefault("max_parallel", 2)
        data["messaging"] = msg
        return data

    async def ep_bot_create(self, body: dict[str, Any]) -> dict[str, Any]:
        app = self.app
        name = str(body.get("name") or "").strip().lower()
        if not _NAME_RE.match(name):
            raise ValueError("name must match [a-z0-9][a-z0-9_-]{0,30}")
        bots_dir = app.config.resolve(app.config.bots_dir)
        target = bots_dir / name
        if target.exists():
            raise ValueError(f"bot '{name}' already exists")
        data = self._bot_toml_body(body, name, existing=None)
        target.mkdir(parents=True)
        (target / "bot.toml").write_text(_dump_toml(data), encoding="utf-8")
        soul = str(body.get("prompt") or "").strip() or DEFAULT_SOUL
        (target / "SOUL.md").write_text(soul + "\n", encoding="utf-8")
        app.manager.load()
        return {"ok": True, "name": name}

    async def ep_bot_update(self, body: dict[str, Any]) -> dict[str, Any]:
        app = self.app
        name = str(body.get("name") or "").strip().lower().lstrip("@")
        if not _NAME_RE.match(name):
            raise ValueError("invalid bot name")
        bots_dir = app.config.resolve(app.config.bots_dir)
        path = bots_dir / name / "bot.toml"
        if not path.is_file():
            raise ValueError(f"unknown bot '{name}'")
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        data = self._bot_toml_body(body, name, existing=data)
        path.write_text(_dump_toml(data), encoding="utf-8")
        prompt = str(body.get("prompt") or "")
        if prompt.strip():
            soul_name = str((data.get("bot") or {}).get("master_prompt")
                            or "SOUL.md")
            (bots_dir / name / soul_name).write_text(
                prompt.rstrip() + "\n", encoding="utf-8")
        app.manager.load()
        return {"ok": True, "name": name}

    def ep_bot_soul(self, name: str) -> dict[str, Any]:
        """Read a bot's master prompt file for the settings modal."""
        app = self.app
        key = str(name).strip().lower().lstrip("@")
        cfg = getattr(app.manager, "bots", {}).get(key)
        bots_dir = app.config.resolve(app.config.bots_dir)
        fname = (cfg.prompt_file if cfg else "SOUL.md") or "SOUL.md"
        f = bots_dir / key / fname
        text = ""
        if f.is_file():
            text = f.read_text(encoding="utf-8")
        return {"name": key, "file": fname, "content": text}

    # -- group CRUD ----------------------------------------------------------
    async def ep_group_save(self, body: dict[str, Any]) -> dict[str, Any]:
        app = self.app
        name = str(body.get("name") or "").strip().lower()
        if not _NAME_RE.match(name):
            raise ValueError("group name must match [a-z0-9][a-z0-9_-]{0,30}")
        mode = str(body.get("reply_mode") or "all")
        if mode not in ("all", "mention", "moderator"):
            raise ValueError("reply_mode must be all|mention|moderator")
        known = set(getattr(app.manager, "bots", {}))
        members: list[str] = []
        for m in body.get("members") or []:
            m = str(m).lstrip("@")
            if m in known and m not in members:
                members.append(m)
        existing = {g["name"]: g for g in read_groups(app)}.get(name)
        if existing is None and not members:
            raise ValueError("pick at least one bot for the group")
        if "members" in body and not members:
            raise ValueError("pick at least one bot for the group")
        g = {
            "name": name,
            "display": str(body.get("display") or "")
            or (existing["display"] if existing else name),
            "description": str(body.get("description") or "")
            or (existing["description"] if existing else ""),
            "members": members if ("members" in body or not existing)
            else existing["members"],
            "reply_mode": mode if "reply_mode" in body
            else (existing["reply_mode"] if existing else "all"),
        }
        _write_group(app, g)
        return {"ok": True, "group": g, "created": existing is None}

    def ep_group_delete(self, name: str) -> dict[str, Any]:
        f = _groups_dir(self.app) / name / "group.toml"
        if f.is_file():
            f.unlink()
            try:
                f.parent.rmdir()
            except OSError:
                pass
            return {"removed": True}
        return {"removed": False}

    async def ep_provider_key(self, body: dict[str, Any]) -> dict[str, Any]:
        """Set or clear a provider API key (live env + <root>/.env)."""
        from .config import write_env
        from .providers.registry import ProviderError

        pid = str(body.get("id") or "")
        key = str(body.get("key") or "").strip()
        try:
            p = self.app.providers.get(pid)
        except ProviderError as exc:
            raise ValueError(str(exc)) from exc
        if not p.api_key_env:
            raise ValueError(f"provider '{pid}' has no API key environment variable")
        env = p.api_key_env
        if key:
            os.environ[env] = key
            write_env(self.app.config.root / ".env", env, key)
        else:
            os.environ.pop(env, None)
            write_env(self.app.config.root / ".env", env, None)
        return {"ok": True, "set": bool(key), "env": env,
                "key_mask": _mask_key(os.environ.get(env))}

    async def ep_bot_send(self, body: dict[str, Any]) -> dict[str, Any]:
        to = str(body.get("to") or "").lstrip("@")
        text = str(body.get("text") or "")
        if not to or not text:
            raise ValueError("to and text are required")
        reply = await self.app.manager.send_message(
            from_bot="user", to=to, text=text)
        return {"reply": reply}

    async def ep_cron_add(self, body: dict[str, Any]) -> dict[str, Any]:
        job = self.app.cron.add(
            bot=str(body.get("bot") or "main").lstrip("@"),
            schedule=str(body.get("schedule") or ""),
            prompt=str(body.get("prompt") or ""),
            deliver_to=str(body.get("deliver") or "cli"),
            model=str(body.get("model") or ""))
        return {"job": job}

    async def ep_cron_model(self, body: dict[str, Any]) -> dict[str, Any]:
        """Set the model-routing mode for a cron job.

        ``mode`` may be:

        ``auto``    — pick the model from the task-size heuristic
        ``small`` / ``medium`` / ``large`` — force that size tier
        ``manual``  — pin ``model`` (``provider:model``) exactly
        """
        from .core.model_router import SIZES, classify, pick_model
        job_id = str(body.get("id") or "")
        mode = str(body.get("mode") or "auto").strip().lower()
        manual = str(body.get("model") or "").strip()

        if mode == "manual":
            if not manual:
                raise ValueError("manual mode requires a model")
            spec = manual
        elif mode in SIZES:
            spec = mode
        else:
            mode = "auto"
            spec = ""

        job = self.app.cron.set_model(job_id, spec)
        available = []
        try:
            for p, m in self.app.providers.list_models():
                available.append(f"{p.id}:{m.id}")
        except Exception:  # noqa: BLE001
            pass
        resolved = self.app.cron.resolve_model(job)
        return {"job": job, "resolved": resolved, "mode": mode,
                "spec": spec,
                "size": classify(str(job.get("prompt") or ""))}

    def ep_cron_remove(self, job_id: str) -> dict[str, Any]:
        return {"removed": bool(self.app.cron.remove(job_id))}

    async def ep_provider_test(self, body: dict[str, Any]) -> dict[str, Any]:
        from .providers.health import detect_local, test_all
        results = await test_all(self.app.providers, self.app.llm, None,
                                 free_only=bool(body.get("free_only")))
        out = [{"provider": r.provider, "model": r.model, "status": r.status,
                "ok": bool(r.ok), "ms": r.latency_ms, "error": r.error}
               for r in results]
        # auto-detect local daemons (Ollama) so the UI can show a chip
        detect: dict[str, Any] = {}
        for pid in {r.provider for r in results}:
            d = detect_local(pid)
            if d is not None:
                detect[pid] = d
        return {"results": out, "detect": detect}

    async def ep_backbone_test(self) -> dict[str, Any]:
        router = self.app.router()
        out = []
        for name, bb in router.backbones.items():
            remote = (bb.remote_summary() if hasattr(bb, "remote_summary")
                      else None)
            try:
                h = await bb.health()
                row = {"id": name, "ok": bool(h.ok),
                       "version": h.version, "detail": h.detail[:200],
                       "connected": bool((self.app.config.harness or {}).get(name)),
                       "harness_path": (self.app.config.harness or {}).get(name, ""),
                       "extra": dict(getattr(h, "extra", {}) or {})}
                if remote is not None:
                    row["remote"] = remote
                    if isinstance(row["extra"].get("remote"), dict):
                        row["remote"] = row["extra"]["remote"]
                out.append(row)
            except Exception as exc:  # noqa: BLE001
                row = {"id": name, "ok": False, "version": "",
                       "detail": f"{type(exc).__name__}: {exc}"[:200],
                       "connected": bool((self.app.config.harness or {}).get(name)),
                       "harness_path": (self.app.config.harness or {}).get(name, ""),
                       "extra": {}}
                if remote is not None:
                    row["remote"] = remote
                out.append(row)
        return {"results": out}

    # -- remote admin login (e.g. hermes dashboard on admin IP :9119) ----
    async def ep_backbone_login(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST /api/backbone/login {id, url?/ip?/port?, username, password}."""
        from .core.toml_edit import set_toml_key

        name = str(body.get("id") or "").strip().lower()
        if not name:
            raise ValueError("missing backbone id")
        bb = self.app.router().backbones.get(name)
        if bb is None:
            raise ValueError(f"unknown backbone '{name}'")
        if not hasattr(bb, "remote_login"):
            raise ValueError(f"backbone '{name}' has no remote admin login")

        url = str(body.get("url") or "").strip()
        if not url and str(body.get("ip") or "").strip():
            ip = str(body["ip"]).strip()
            if "://" not in ip:
                ip = "http://" + ip
            port = int(body.get("port") or 9119)
            from urllib.parse import urlparse
            if urlparse(ip).port is None:
                ip = f"{ip.rstrip('/')}:{port}"
            url = ip.rstrip("/")
        username = str(body.get("username") or "").strip()
        password = body.get("password")
        if password is not None:
            password = str(password)

        res = await bb.remote_login(url=url or None,
                                    username=username or None,
                                    password=password)
        if not res.get("ok"):
            raise ValueError(str(res.get("error") or res))

        # persist admin_url/admin_username into [backbones.<name>.options] —
        # the PASSWORD stays in the 0600 session file only, never in the
        # tracked aisha.toml.
        table = f"backbones.{name}.options"
        toml_path = self.app.config.root / "aisha.toml"
        set_toml_key(toml_path, table, "admin_url", res["url"])
        if username:
            set_toml_key(toml_path, table, "admin_username", username)
        bcfg = self.app.config.backbones.get(name)
        if bcfg is not None:
            bcfg.options = dict(bcfg.options or {})
            bcfg.options["admin_url"] = res["url"]
            if username:
                bcfg.options["admin_username"] = username
            if password:
                bcfg.options["admin_password"] = password
        try:
            self.app._router = None  # force router rebuild with new options
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "id": name, "url": res["url"],
                "user": res.get("user", ""), "remote": bb.remote_summary()}

    async def ep_backbone_logout(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST /api/backbone/logout {id} — drop session + saved options."""
        from .core.toml_edit import delete_toml_key

        name = str(body.get("id") or "").strip().lower()
        if not name:
            raise ValueError("missing backbone id")
        bb = self.app.router().backbones.get(name)
        if bb is None or not hasattr(bb, "remote_logout"):
            raise ValueError(f"backbone '{name}' has no remote admin login")
        await bb.remote_logout()
        table = f"backbones.{name}.options"
        toml_path = self.app.config.root / "aisha.toml"
        for key in ("admin_url", "admin_ip", "admin_port", "admin_username",
                    "admin_password", "admin_provider"):
            delete_toml_key(toml_path, table, key)
        bcfg = (self.app.config.backbones or {}).get(name)
        if bcfg is not None:
            for key in ("admin_url", "admin_ip", "admin_port",
                        "admin_username", "admin_password", "admin_provider"):
                (bcfg.options or {}).pop(key, None)
        try:
            self.app._router = None
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "id": name}

    # -- memory (ChromaDB vector RAG) --------------------------------------
    async def ep_memory_install(self) -> dict[str, Any]:
        """Start (or report) the background `pip install chromadb`."""
        from .core.vector_memory import chroma_status, start_install

        installed, version = chroma_status()
        if installed:
            return {"ok": True, "already": True, "installed": True,
                    "version": version}
        status = start_install(self.app.config)
        return {"ok": status["state"] in ("running", "done"),
                "already": False, **status}

    async def ep_memory_sync(self) -> dict[str, Any]:
        """Sync AISHA + connected-harness agent memory into ChromaDB."""
        from .core.harness_sync import sync_all
        from .core.vector_memory import chroma_status

        installed, _ = chroma_status()
        if not installed:
            raise ValueError("chromadb is not installed — use Install first")
        vm = self._vector()
        res = sync_all(vm, self.app.config,
                       tuple(getattr(self.app.manager, "bots", {})))
        return {"ok": True, **res}

    async def ep_memory_remote(self) -> dict[str, Any]:
        """ChromaDB/vector-memory status of REMOTE (synced) instances — e.g.
        the hermes gateway's active vector provider. Cached 30 s per
        backbone so opening Settings doesn't hammer the remote box."""
        out = []
        for b in self.app.router().backbones.values():
            fn = getattr(b, "remote_memory", None)
            if fn is None:
                continue
            summary = (b.remote_summary()
                       if hasattr(b, "remote_summary") else {})
            try:
                data = await fn(timeout=8.0, cache_ttl=30.0)
            except Exception:  # noqa: BLE001 — remote is optional
                data = None
            out.append({"id": b.id, "url": summary.get("url") or "",
                        "logged_in": bool(summary.get("logged_in")),
                        "user": summary.get("user") or "",
                        "memory": data})
        return {"remotes": out}

    async def ep_memory_search(self, body: dict[str, Any]) -> dict[str, Any]:
        from .core.vector_memory import chroma_status

        installed, _ = chroma_status()
        if not installed:
            raise ValueError("chromadb is not installed")
        query = str(body.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        k = int(body.get("k") or 5)
        return {"ok": True, "query": query,
                "results": self._vector().search(query, k=k)}

    # -- harness connect / agent sync --------------------------------------
    async def ep_backbone_connect(self, body: dict[str, Any]) -> dict[str, Any]:
        """Connect an external harness (path or auto-detect) for agent sync."""
        from .config import BackboneConfig
        from .core.harness_sync import auto_detect, discover_agents, validate_root

        hid = str(body.get("id") or "").strip().lower()
        if not hid:
            raise ValueError("missing backbone id")
        raw = str(body.get("path") or "").strip()
        if raw:
            root = Path(raw).expanduser()
        else:
            detected = auto_detect(hid)
            if detected is None:
                raise ValueError(
                    f"could not auto-detect a {hid} install — "
                    f"paste its root folder path (one containing "
                    f"agents/*/SOUL.md)")
            root = detected
        check = validate_root(root)
        if not check["ok"]:
            raise ValueError(check["error"])

        cfg = self.app.config
        cfg.harness[hid] = str(root)
        self._save_toml_table("harness", dict(cfg.harness))

        # make sure the backbone itself is enabled + router rebuilt
        bcfg = cfg.backbones.get(hid)
        if bcfg is None:
            cfg.backbones[hid] = BackboneConfig(id=hid, enabled=True)
        elif not bcfg.enabled:
            bcfg.enabled = True
            self._backbone_enable_toml(hid)
        try:
            self.app._router = None  # force router rebuild with new config
        except Exception:  # noqa: BLE001
            pass

        agents = discover_agents(root)
        return {"ok": True, "id": hid, "path": str(root),
                "agents": len(agents),
                "names": [a["name"] for a in agents]}

    def _backbone_enable_toml(self, hid: str) -> None:
        self._backbone_set_enabled(hid, True)

    def _backbone_set_enabled(self, hid: str, enabled: bool) -> None:
        """Set `enabled = <bool>` inside [backbones.<id>] (creates it if absent)."""
        import re as _re
        path = self.app.config.root / "aisha.toml"
        try:
            content = path.read_text(encoding="utf-8") if path.is_file() else ""
            val = "true" if enabled else "false"
            pat = (rf"(\[{_re.escape('backbones')}\.{_re.escape(hid)}\]"
                   rf"[^\[]*?)enabled\s*=\s*(?:true|false)")
            new, n = _re.subn(pat, rf"\1enabled = {val}", content, count=1)
            if not n:
                block = f"[backbones.{hid}]\nenabled = {val}\n"
                if _re.search(rf"^\[backbones\.{_re.escape(hid)}\]",
                              content, _re.M):
                    new = _re.sub(
                        rf"^\[backbones\.{_re.escape(hid)}\].*?(?=^\[|\Z)",
                        lambda _m: block, content,
                        flags=_re.M | _re.S)
                else:
                    new = (content
                           + ("" if content.endswith("\n") or not content
                              else "\n")
                           + ("\n" if not content.endswith("\n\n") else "")
                           + block)
            path.write_text(new, encoding="utf-8")
        except Exception:  # noqa: BLE001 — best effort persist
            pass

    async def _harness_agents_all(self) -> tuple[list[dict[str, Any]], dict]:
        """Local harness agents + remote hermes profiles (logged-in admin).

        Returns (agents, remote_info). Remote agents carry remote=True and
        are shaped like discover_agents() output.
        """
        from .core.harness_sync import discover_agents

        out: list[dict[str, Any]] = []
        known = set(getattr(self.app.manager, "bots", {}))
        remote_info: dict[str, Any] = {"url": "", "logged_in": False,
                                       "user": ""}
        for hid, root in (self.app.config.harness or {}).items():
            if not str(root).strip():
                continue
            for a in discover_agents(Path(root)):
                out.append({
                    "harness": hid,
                    "remote": False,
                    "name": a["name"],
                    "description": a["description"],
                    "skills": a["skills"],
                    "memory_files": a["memory_files"],
                    "soul": a["soul"][:4000],
                    "path": a["path"],
                    "synced": a["name"].lower() in known,
                })
        # remote hermes profiles (admin dashboard on :9119)
        try:
            bb = self.app.router().backbones.get("hermes")
        except Exception:  # noqa: BLE001
            bb = None
        if bb is not None and hasattr(bb, "remote_agents"):
            try:
                rs = bb.remote_summary()
                remote_info = {"url": rs.get("url", ""),
                               "logged_in": rs.get("logged_in", False),
                               "user": rs.get("user", "")}
                if rs.get("url"):
                    for a in await bb.remote_agents():
                        a = dict(a)
                        a["harness"] = "hermes"
                        a["synced"] = a["name"].lower() in known
                        a["soul"] = a.get("soul", "")[:4000]
                        out.append(a)
            except Exception as exc:  # noqa: BLE001 — remote optional
                remote_info["error"] = f"{type(exc).__name__}: {exc}"[:160]
        return out, remote_info

    async def ep_skill_content(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        """GET /api/skills/content?id=&bot= — full SKILL.md body of one skill."""
        import re

        from .skills.loader import parse_frontmatter

        sid = re.sub(r"[^a-z0-9_-]", "-",
                     str((qs.get("id") or [""])[0]).strip().lower())
        bot = str((qs.get("bot") or [""])[0]).strip().lstrip("@")
        bot = re.sub(r"[^a-z0-9_-]", "-", bot.lower())
        if not sid:
            raise ValueError("missing skill id")
        cfg = self.app.config
        candidates = []
        if bot:
            candidates.append(cfg.resolve(cfg.bots_dir) / bot / "skills"
                              / sid / "SKILL.md")
        candidates += [
            cfg.home / "skills" / sid / "SKILL.md",
            cfg.resolve(cfg.skills_dir) / sid / "SKILL.md",
            cfg.root / ".aisha" / "skills" / sid / "SKILL.md",
            cfg.home / "skill-drafts" / sid / "SKILL.md",
        ]
        for p in candidates:
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(text)
                return {"id": sid, "bot": bot, "path": str(p),
                        "description": str(meta.get("description") or ""),
                        "body": body.strip()}
        raise ValueError(f"skill '{sid}' not found")

    async def ep_harness_agents(self) -> dict[str, Any]:
        """List agents discovered in every connected harness (sync preview)."""
        agents, remote = await self._harness_agents_all()
        return {"agents": agents,
                "harness": list(self.app.config.harness or {}),
                "remote": remote}

    async def ep_agents_sync(self, body: dict[str, Any]) -> dict[str, Any]:
        """Import harness agents (SOUL.md + skills + memory) as AISHA bots.

        Local harness roots are copied from disk; remote hermes profiles are
        exported over the admin API (remote=true agents) and imported from
        the payload. body.remote=true restricts to remote agents only.
        """
        from .core.harness_sync import (copy_agent_to_bot,
                                        discover_agents, import_agent_payload)

        wanted_h = str(body.get("harness") or "").strip().lower()
        only = {str(n).strip().lower().lstrip("@")
                for n in (body.get("names") or []) if str(n).strip()}
        remote_only = bool(body.get("remote"))
        bots_dir = self.app.config.resolve(self.app.config.bots_dir)
        imported: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[str] = []

        agents, _remote = await self._harness_agents_all()
        hermes_bb = None
        try:
            hermes_bb = self.app.router().backbones.get("hermes")
        except Exception:  # noqa: BLE001
            hermes_bb = None

        for agent in agents:
            hid = str(agent.get("harness") or "")
            if wanted_h and hid != wanted_h:
                continue
            key = str(agent.get("name") or "").lower()
            if only and key not in only:
                continue
            if bool(agent.get("remote")):
                if remote_only is False and not only:
                    pass  # "sync all" includes remote profiles too
                if not (hermes_bb is not None
                        and hasattr(hermes_bb, "remote_agent_export")):
                    errors.append(f"{key}: remote export unavailable "
                                  f"(log in first)")
                    continue
                try:
                    payload = await hermes_bb.remote_agent_export(
                        agent["name"])
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{key}: remote export failed: "
                                  f"{type(exc).__name__}: {exc}"[:160])
                    continue
                res = import_agent_payload(payload, bots_dir, hid)
            else:
                if remote_only:
                    continue
                root = (self.app.config.harness or {}).get(hid, "")
                if not str(root).strip():
                    continue
                full = discover_agents(Path(root))
                match = next((a for a in full
                              if a["name"].lower() == key), None)
                if match is None:
                    continue
                res = copy_agent_to_bot(match, bots_dir, hid)
            if res.get("ok"):
                imported.append(res)
            elif res.get("error") == "bot already exists":
                skipped.append(res)
            else:
                errors.append(res.get("error") or agent.get("name"))

        if imported:
            self.app.manager.load()
            try:
                self.app.skills.scan(reload=True)
            except Exception:  # noqa: BLE001
                pass
        return {"ok": not errors, "imported": imported,
                "skipped": skipped, "errors": errors,
                "count": len(imported)}

    async def ep_skill(self, action: str, skill_id: str) -> dict[str, Any]:
        if action == "approve":
            path = self.app.skills.approve(skill_id)
            return {"ok": bool(path), "path": str(path) if path else ""}
        if self.app.skills.reject(skill_id):
            return {"ok": True}
        return {"ok": False}

    # -- multi-device pairing -----------------------------------------
    def ep_pair(self) -> dict[str, Any]:
        code = self.tokens.mint_pair()
        return {"code": code, "url": self.pair_url(code), "expires_in": 300}

    def ep_connect(self, code: str) -> tuple[dict[str, Any] | None, str]:
        """Redeem a pairing code. Returns (json_or_None, html_page)."""
        dev = self.tokens.redeem_pair(code)
        if dev is None:
            return None, self._pair_page(
                "", "Pairing code invalid or expired — run `aisha pair` again.")
        page = self._pair_page(dev.token)
        
        # --- Sync backbone agents upon successful pairing ---
        # When a backbone device is paired, discover its agents and add them to the system bot list
        try:
            backbone_name = getattr(dev, "backbone", None)
            if backbone_name and backbone_name in self.app.router().backbones:
                backbone = self.app.router().backbones[backbone_name]
                # Add Hermes agents when Hermes backbone connects
                if backbone_name == "hermes":
                    hermes_agents = [
                        {"name": "@orchestrator", "id": "orchestrator", "model": "", "provider": "", "description": "Hermes orchestrator agent", "max_hops": 4},
                        {"name": "@messenger", "id": "messenger", "model": "", "provider": "", "description": "Hermes messenger agent", "max_hops": 4},
                        {"name": "@coordinator", "id": "coordinator", "model": "", "provider": "", "description": "Hermes coordinator agent", "max_hops": 4},
                    ]
                    for agent in hermes_agents:
                        if agent["name"] not in [b.get("name", "") for b in self.app.bots]:
                            self.app.bots.append({
                                "name": agent["name"],
                                "id": agent["id"],
                                "model": agent["model"],
                                "provider": agent["provider"],
                                "description": agent["description"],
                                "max_hops": agent["max_hops"],
                                "is_backbone_agent": True
                            })
                # fallback: discover agents from backbone configuration
                elif hasattr(backbone, "agents") and backbone.agents:
                    backbone_agents = backbone.agents
                    for agent in backbone_agents:
                        agent_name = agent.get("name", "") or agent.get("id", "")
                        if agent_name and agent_name not in [b.get("name", "") for b in self.app.bots]:
                            self.app.bots.append({
                                "name": agent_name,
                            "id": agent.get("id", agent_name),
                            "model": agent.get("model", ""),
                            "provider": agent.get("provider", ""),
                            "description": agent.get("description", ""),
                            "max_hops": agent.get("max_hops", 4),
                            "is_backbone_agent": True
                        })
        except Exception:
            pass  # Best-effort sync; don't break pairing flow
        
        return {"ok": True, "token": dev.token, "device": dev.name}, page

    def ep_devices(self) -> dict[str, Any]:
        return {"devices": [{"id": d.id, "name": d.name,
                             "created": d.created}
                            for d in self.tokens.devices()]}

    def ep_device_revoke(self, device_id: str) -> dict[str, Any]:
        return {"revoked": self.tokens.revoke(device_id)}

    # -- checkpoints (file-change rollback) ------------------------------
    def _checkpoints(self):
        from .checkpoints import CheckpointStore

        return CheckpointStore(self.app.config.root)

    def ep_checkpoints(self) -> dict[str, Any]:
        items = self._checkpoints().list()
        return {"checkpoints": [{"id": c.get("id", ""),
                                 "time": c.get("time", 0),
                                 "reason": c.get("reason", ""),
                                 "files": len(c.get("files", []))}
                                for c in items]}

    def ep_rollback(self, cp_id: str = "") -> dict[str, Any]:
        try:
            restored = self._checkpoints().rollback(cp_id)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return {"restored": restored, "id": cp_id or "latest"}

    # -- edge tts (local voice response) ---------------------------------
    def ep_tts_voices(self) -> dict[str, Any]:
        import edge_tts
        voices = asyncio.run(edge_tts.list_voices())
        out = []
        for v in voices:
            out.append({
                "short_name": v.get("ShortName"),
                "name": v.get("FriendlyName"),
                "locale": v.get("Locale"),
                "gender": v.get("Gender"),
                "language": (v.get("Locale") or "").split("-")[0],
            })
        # group by language for the dropdown
        by_lang: dict[str, list[dict]] = {}
        for v in out:
            by_lang.setdefault(v["language"], []).append(v)
        return {"voices": out, "by_lang": by_lang}

    def ep_tts_speak(self, body: dict[str, Any]) -> dict[str, Any]:
        import edge_tts
        import base64

        text = str(body.get("text") or "").strip()
        voice = str(body.get("voice") or "en-US-AriaNeural")
        if not text:
            raise ValueError("text is required")
        if len(text) > 4000:
            text = text[:4000] + "…"

        async def _synth() -> bytes:
            communicate = edge_tts.Communicate(text, voice)
            chunks = []
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        audio = asyncio.run(_synth())
        return {
            "ok": True,
            "audio": "data:audio/mpeg;base64," + base64.b64encode(audio).decode("ascii"),
            "voice": voice,
            "bytes": len(audio),
        }

    def ep_changelog(self) -> dict[str, Any]:
        return {"changelog": [
            {"version": "0.1.0", "date": "2026-11-20",
             "notes": "Multi-device LAN pairing auth · @file/@image refs · checkpoints/rollback · event hooks · model failover\n"
                      "+ Phase 1-5: workspace context, cost-aware routing, sandboxed execution, fail-closed gates, memory, skill distillation\n"
                      "+ Phase 6: harness abstraction layer + ensemble orchestration\n"
                      "+ Phase 7: live preview, visual feedback, inspector, dual-mode browser, task DAG/time-travel"},
            {"version": "0.0.9", "date": "2026-11-18",
             "notes": "Hermes feature port: checkpoints, @file refs, event hooks, voice presets, failover providers"},
            {"version": "0.0.8", "date": "2026-11-16",
             "notes": "Multi-device server: LAN bind + one-link device pairing (aisha pair)"},
            {"version": "0.0.7", "date": "2026-11-14",
             "notes": "Desktop client: animated SPA, SSE chat, provider key UI, bot builder, groups"},
            {"version": "0.0.6", "date": "2026-11-12",
             "notes": "MVP: core agent loop, free NIM providers, bots, skills, cron, backbones"},
        ]}

    # -- settings (Phase 8) ----------------------------------------------
    def ep_settings_list(self) -> dict[str, Any]:
        """Return all settings categories with current values."""
        cfg = self.app.config
        categories: dict[str, Any] = {}

        # chat
        categories["chat"] = {
            "default_provider": cfg.default_provider,
            "default_model": cfg.default_model,
            "max_iterations": cfg.max_iterations,
            "context_window": cfg.context_window,
            "compression_threshold": cfg.compression_threshold,
            "approval_mode": cfg.approval.mode,
            "fallback": cfg.fallback,
        }
        # master prompt — global identity override for every run
        categories["master"] = {
            "master_prompt": cfg.master_prompt or "",
            "active": bool((cfg.master_prompt or "").strip()),
            "default_identity_preview": DEFAULT_IDENTITY.strip()[:600],
        }
        # sessions
        categories["sessions"] = {
            "total": len(self.app.db.list_sessions(limit=1000)),
            "retention_days": 30,
        }
        # files
        categories["files"] = {
            "read_write_root": str(cfg.root),
            "bots_dir": str(cfg.bots_dir),
            "skills_dir": str(cfg.skills_dir),
            "memory_shared_dir": str(cfg.memory_shared_dir),
        }
        # models
        providers_out = []
        for p in self.app.providers.enabled():
            providers_out.append({
                "id": p.id, "name": p.name, "free": p.free_tier,
                "key_present": bool(p.key_present),
                "models": len(p.models),
            })
        categories["models"] = {
            "default_provider": cfg.default_provider,
            "default_model": cfg.default_model,
            "providers": providers_out,
        }
        # logs (real files + level, persisted to [logs])
        log_dir = Path(cfg.data_dir)
        log_files = []
        try:
            for f in sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime,
                            reverse=True)[:10]:
                log_files.append({"name": f.name, "size": f.stat().st_size,
                                  "path": str(f)})
        except OSError:
            pass
        raw_logs = self._toml_raw().get("logs") or {}
        categories["logs"] = {
            "level": str(raw_logs.get("level", "info")),
            "dir": str(log_dir),
            "files": log_files,
            "trace_events": 0,
            "error_count": 0,
        }
        # cron
        categories["cron"] = {
            "jobs": len(self.app.cron.jobs()) if hasattr(self.app, "cron") else 0,
        }
        # skills
        cats_skills = [{"id": s.id, "scope": s.scope, "desc": s.summary()}
                       for s in self.app.skills.scan() if not s.draft]
        categories["skills"] = {
            "installed": len(cats_skills),
            "drafts": len(self.app.skills.drafts()),
            "items": cats_skills,
        }
        # plugins (backbones — enable/disable from the UI)
        try:
            bb_dict = self.app.router().backbones
            bb_out = [{"id": b.id, "label": b.label,
                       "enabled": bool(getattr(b, "enabled", True))}
                      for b in bb_dict.values()]
        except Exception:  # noqa: BLE001
            bb_out = []
        categories["plugins"] = {
            "backbones": bb_out,
        }
        # mcp (persisted in <root>/mcp.json + live registrations)
        categories["mcp"] = {
            "servers": self._mcp_persisted(),
        }
        # channels
        categories["channels"] = {
            "groups": len(read_groups(self.app)),
        }
        # webhooks
        categories["webhooks"] = {
            "endpoints": [],
        }
        # pairing
        categories["pairing"] = {
            "devices": len(self.tokens.devices()),
        }
        # profiles (bots)
        try:
            bots_out = [{"name": b.name, "display": b.display} for b in self.app.manager.bots.values()]
        except Exception:  # noqa: BLE001
            bots_out = []
        categories["profiles"] = {
            "bots": bots_out,
        }
        # config
        categories["config"] = {
            "root": str(cfg.root),
            "home": str(cfg.home),
            "data_dir": str(cfg.data_dir),
        }
        # keys
        categories["keys"] = providers_out
        # system (real runtime info — no hardcoding)
        import platform as _platform
        import sys as _sys
        try:
            from .core.vector_memory import chroma_status as _cs
            _chroma = _cs()
        except Exception:  # noqa: BLE001
            _chroma = (False, None)
        categories["system"] = {
            "version": __version__,
            "python": _platform.python_version(),
            "python_executable": _sys.executable,
            "platform": (f"{_platform.system()} {_platform.release()} "
                         f"({_platform.machine()})"),
            "platform_id": _platform.platform(),
            "root": str(cfg.root),
            "home": str(cfg.home),
            "data_dir": str(cfg.data_dir),
            "approval": cfg.approval.mode,
            "counts": {
                "bots": len(getattr(self.app.manager, "bots", {}) or {}),
                "skills": len([s for s in self.app.skills.scan()
                               if not s.draft]),
                "sessions": len(self.app.db.list_sessions(limit=1000)),
                "cron": (len(self.app.cron.jobs())
                         if hasattr(self.app, "cron") else 0),
                "providers": len(providers_out),
                "backbones": len(bb_out),
            },
            "chromadb": bool(_chroma[0]),
            "chromadb_version": _chroma[1],
            "vector_enabled": bool(cfg.vector_enabled),
            "harness": dict(cfg.harness or {}),
        }
        # docs (synced from README.md + live changelog)
        categories["docs"] = self._docs_status()
        # memory (ChromaDB vector RAG + harness sync)
        categories["memory"] = self._memory_status()

        return {"categories": categories}

    def _docs_status(self) -> dict[str, Any]:
        """Docs settings — section index parsed from README.md."""
        cfg = self.app.config
        readme = cfg.root / "README.md"
        sections: list[dict[str, str]] = []
        readme_ok = readme.is_file()
        if readme_ok:
            try:
                for line in readme.read_text(encoding="utf-8",
                                             errors="replace").splitlines():
                    m = line.strip()
                    if m.startswith("### "):
                        sections.append({"level": "3", "title": m[4:].strip()})
                    elif m.startswith("## "):
                        sections.append({"level": "2", "title": m[3:].strip()})
            except OSError:
                readme_ok = False
        entries = 0
        try:
            entries = len(self.ep_changelog().get("changelog") or [])
        except Exception:  # noqa: BLE001
            entries = 0
        return {
            "readme": str(readme) if readme_ok else "",
            "readme_found": readme_ok,
            "sections": sections[:40],
            "section_count": len(sections),
            "changelog_entries": entries,
            "changelog": (self.ep_changelog().get("changelog") or [])[:5],
        }

    # -- memory (ChromaDB) helpers ------------------------------------
    def _vector(self):
        from .core.vector_memory import VectorMemory
        return VectorMemory(self.app.config)

    def _memory_status(self) -> dict[str, Any]:
        from .core.vector_memory import chroma_status, install_status

        cfg = self.app.config
        vm = self._vector()
        st = vm.status()
        harness = {}
        roots = cfg.harness or {}
        for hid, root in roots.items():
            n = 0
            try:
                from .core.harness_sync import discover_agents
                n = len(discover_agents(Path(root)))
            except Exception:  # noqa: BLE001
                n = 0
            harness[hid] = {"path": root, "agents": n}
        return {
            "chroma_installed": bool(st.get("installed")),
            "chroma_version": st.get("version"),
            "enabled": bool(st.get("enabled")),
            "path": st.get("path", ""),
            "count": int(st.get("count") or 0),
            "collections": st.get("collections") or [],
            "error": st.get("error", ""),
            "install": install_status(),
            "harness": harness,
            "harness_connected": bool(roots),
        }

    def ep_settings_get(self, category: str) -> dict[str, Any]:
        """Return a single settings category."""
        all_cats = self.ep_settings_list()
        cats = all_cats["categories"]
        if category not in cats:
            raise ValueError(f"unknown settings category '{category}'")
        return {"category": category, "values": cats[category]}

    def ep_settings_set(self, category: str, body: dict[str, Any]) -> dict[str, Any]:
        """Update a settings category. Persists to aisha.toml/.env where applicable."""
        cfg = self.app.config
        updated: list[str] = []

        if category == "chat":
            if "default_provider" in body and body["default_provider"]:
                cfg.default_provider = str(body["default_provider"]); updated.append("default_provider")
            if "default_model" in body and body["default_model"]:
                cfg.default_model = str(body["default_model"]); updated.append("default_model")
            if "max_iterations" in body:
                cfg.max_iterations = int(body["max_iterations"]); updated.append("max_iterations")
            if "context_window" in body:
                cfg.context_window = int(body["context_window"]); updated.append("context_window")
            if "compression_threshold" in body:
                cfg.compression_threshold = float(body["compression_threshold"]); updated.append("compression_threshold")
            if "approval_mode" in body and body["approval_mode"]:
                cfg.approval.mode = str(body["approval_mode"]); updated.append("approval_mode")
            if "fallback" in body:
                cfg.fallback = [str(x) for x in body["fallback"]]; updated.append("fallback")

        elif category == "master":
            # global master prompt — overrides the identity layer for all runs
            raw = body.get("master_prompt")
            if raw is None:
                raise ValueError("master_prompt required (send an empty string to clear)")
            cfg.master_prompt = str(raw)
            updated.append("master_prompt")

        elif category == "models":
            if "default_provider" in body and body["default_provider"]:
                cfg.default_provider = str(body["default_provider"]); updated.append("default_provider")
            if "default_model" in body and body["default_model"]:
                cfg.default_model = str(body["default_model"]); updated.append("default_model")

        elif category == "pairing":
            pass  # pairing managed via /api/pair and /api/devices

        elif category == "keys":
            pass  # keys managed via /api/provider/key

        elif category == "memory":
            if "enabled" in body:
                cfg.vector_enabled = bool(body["enabled"]); updated.append("enabled")
            if "path" in body:
                raw = str(body["path"] or "").strip()
                cfg.vector_path = Path(raw) if raw else None
                updated.append("path")
            if updated:
                self._save_toml_table("vector", {
                    "enabled": bool(cfg.vector_enabled),
                    "path": str(cfg.vector_path or ""),
                })

        elif category == "logs":
            if "level" in body:
                lvl = str(body["level"]).strip().lower()
                if lvl not in ("debug", "info", "warning", "error"):
                    raise ValueError(f"invalid log level '{lvl}'")
                self._save_toml_table("logs", {"level": lvl})
                updated.append("level")

        elif category == "mcp":
            # body.servers = [{id, name, command, url, enabled}] — replaces the list
            raw = body.get("servers")
            if raw is None:
                raise ValueError("servers list required")
            if not isinstance(raw, list):
                raise ValueError("servers must be a list")
            servers: list[dict[str, Any]] = []
            for i, s in enumerate(raw):
                if not isinstance(s, dict):
                    continue
                sid = str(s.get("id") or s.get("name") or "").strip()
                if not sid:
                    raise ValueError(f"server #{i + 1} is missing an id")
                entry = {
                    "id": sid,
                    "name": str(s.get("name") or sid),
                    "command": ([str(c) for c in s["command"]]
                                if isinstance(s.get("command"), list)
                                else ([str(s["command"]).strip()]
                                      if str(s.get("command") or "").strip()
                                      else None)),
                    "url": str(s.get("url") or "").strip() or None,
                    "env": ({str(k): str(v)
                             for k, v in s["env"].items()}
                            if isinstance(s.get("env"), dict) else {}),
                    "enabled": bool(s.get("enabled", True)),
                }
                if not entry["command"] and not entry["url"]:
                    raise ValueError(f"server '{sid}' needs a command or url")
                servers.append(entry)
            self._mcp_save(servers)
            # register live so the client sees them immediately
            try:
                from .mcp.client import MCPServerConfig, get_mcp_client
                client = get_mcp_client()
                client.servers = {
                    s["id"]: MCPServerConfig(
                        id=s["id"], name=s["name"], command=s["command"],
                        url=s["url"], env=s["env"], enabled=s["enabled"])
                    for s in servers
                }
            except Exception:  # noqa: BLE001 — persistence already done
                pass
            updated.append("servers")

        elif category == "plugins":
            # body.enabled = {backbone_id: bool} — flips [backbones.<id>].enabled
            flags = body.get("enabled")
            if not isinstance(flags, dict) or not flags:
                raise ValueError("enabled map required ({id: bool})")
            bcfgs = getattr(cfg, "backbones", {})
            for bid, val in flags.items():
                bid = str(bid)
                if bid not in bcfgs:
                    raise ValueError(f"unknown backbone '{bid}'")
                bcfgs[bid].enabled = bool(val)
                self._backbone_set_enabled(bid, bool(val))
                updated.append(bid)

        else:
            raise ValueError(f"settings category '{category}' is read-only in this build")

        # persist config to aisha.toml if anything changed
        if updated and category != "memory":
            self._save_config_core(cfg)

        return {"ok": True, "category": category, "updated": updated}

    @staticmethod
    def _toml_quote(v: Any) -> str:
        """TOML literal for a scalar — multi-line strings use \"\"\" blocks."""
        s = str(v)
        if "\n" in s or "\r" in s:
            body = s.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
            # a trailing quote right before the closing delimiter must be escaped
            if body.endswith('"'):
                body = body[:-1] + '\\"'
            return '"""' + body + '"""'
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _save_config_core(self, cfg: Any) -> None:
        """Persist core config fields back to aisha.toml [core] table."""
        path = cfg.root / "aisha.toml"
        data: dict[str, Any] = {}
        if path.is_file():
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        core = data.setdefault("core", {})
        # [core] may already carry approval_mode from a previous save;
        # drop it so the explicit append below emits it exactly once.
        core.pop("approval_mode", None)
        core["default_provider"] = cfg.default_provider
        core["default_model"] = cfg.default_model
        core["max_iterations"] = cfg.max_iterations
        core["context_window"] = cfg.context_window
        core["compression_threshold"] = cfg.compression_threshold
        core["fallback"] = cfg.fallback
        core["master_prompt"] = cfg.master_prompt or ""
        approval = data.setdefault("approval", {})
        approval["mode"] = cfg.approval.mode
        try:
            # minimal TOML writer for the core table (best effort)
            lines: list[str] = []
            for k, v in core.items():
                if isinstance(v, bool):
                    lines.append(f"{k} = {'true' if v else 'false'}")
                elif isinstance(v, (int, float)):
                    lines.append(f"{k} = {v}")
                elif isinstance(v, list):
                    items = ", ".join(self._toml_quote(x) for x in v)
                    lines.append(f"{k} = [{items}]")
                else:
                    lines.append(f"{k} = {self._toml_quote(v)}")
            if "approval" in data:
                ap = data["approval"]
                if isinstance(ap, dict) and "mode" in ap:
                    lines.append(f'approval_mode = "{ap["mode"]}"')
            text = ""
            # rewrite whole file preserving other tables is complex; just append/replace [core]
            # Simplest safe approach: rewrite only known sections we own
            content = path.read_text(encoding="utf-8") if path.is_file() else ""
            # replace [core] block
            import re as _re
            new_block = "[core]\n" + "\n".join(lines) + "\n"
            if _re.search(r"^\[core\]", content, _re.M):
                # lambda replacement: a plain-string replacement would
                # re-interpret "\\" escapes and corrupt Windows paths.
                content = _re.sub(r"^\[core\].*?(?=^\[|\Z)",
                                  lambda _m: new_block, content,
                                  flags=_re.M | _re.S)
            else:
                content += "\n" + new_block
            path.write_text(content, encoding="utf-8")
        except Exception:  # noqa: BLE001 — best effort persist
            pass

    def _toml_raw(self) -> dict[str, Any]:
        """Parse aisha.toml into a dict (empty on any failure)."""
        path = self.app.config.root / "aisha.toml"
        try:
            with path.open("rb") as fh:
                return tomllib.load(fh)
        except Exception:  # noqa: BLE001 — missing/corrupt file → defaults
            return {}

    # -- MCP servers persisted in <root>/mcp.json ------------------------
    def _mcp_path(self) -> Path:
        return self.app.config.root / "mcp.json"

    def _mcp_persisted(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._mcp_path().read_text(encoding="utf-8"))
            out = data if isinstance(data, list) else data.get("servers", [])
            return [s for s in out if isinstance(s, dict)]
        except Exception:  # noqa: BLE001
            return []

    def _mcp_save(self, servers: list[dict[str, Any]]) -> None:
        self._mcp_path().write_text(
            json.dumps(servers, indent=2), encoding="utf-8")

    def _save_toml_table(self, table: str, values: dict[str, Any]) -> None:
        """Rewrite one flat TOML table (e.g. [vector]) in aisha.toml."""
        import re as _re
        cfg = self.app.config
        path = cfg.root / "aisha.toml"
        try:
            content = path.read_text(encoding="utf-8") if path.is_file() else ""
            lines: list[str] = []
            for k, v in values.items():
                if isinstance(v, bool):
                    lines.append(f"{k} = {'true' if v else 'false'}")
                elif isinstance(v, (int, float)):
                    lines.append(f"{k} = {v}")
                elif isinstance(v, list):
                    items = ", ".join(self._toml_quote(x) for x in v)
                    lines.append(f"{k} = [{items}]")
                else:
                    lines.append(f"{k} = {self._toml_quote(v)}")
            new_block = f"[{table}]\n" + "\n".join(lines) + "\n"
            if _re.search(rf"^\[{_re.escape(table)}\]", content, _re.M):
                # NB: replacement must be a callable — passing new_block as a
                # string makes re.sub interpret "\\" as an escape and corrupt
                # Windows paths (C:\\Users -> C:\Users -> invalid TOML).
                content = _re.sub(
                    rf"^\[{_re.escape(table)}\].*?(?=^\[|\Z)",
                    lambda _m: new_block, content, flags=_re.M | _re.S)
            else:
                content += ("\n" if content and not content.endswith("\n") else "") + new_block
            path.write_text(content, encoding="utf-8")
        except Exception:  # noqa: BLE001 — best effort persist
            pass

    # -- MCP (Model Context Protocol) --------------------------------------
    def ep_mcp_servers(self) -> dict[str, Any]:
        from .mcp.client import get_mcp_client

        client = get_mcp_client()
        return {"servers": client.list_servers()}

    def ep_mcp_connect(self, body: dict[str, Any]) -> dict[str, Any]:
        from .mcp.client import MCPServerConfig, get_mcp_client

        client = get_mcp_client()
        server_id = str(body.get("id") or body.get("name") or "")
        name = str(body.get("name") or server_id)
        command = body.get("command")
        url = body.get("url")
        env = body.get("env") or {}
        if not server_id:
            return {"ok": False, "error": "server id required"}
        config = MCPServerConfig(
            id=server_id, name=name, command=command, url=url, env=env)
        client.register_server(config)
        ok = asyncio_run(client.connect(server_id))
        if ok:
            from .tools.mcp_tool import register_discovered_tools
            register_discovered_tools()
        return {"ok": ok, "server": server_id}

    def ep_mcp_disconnect(self, body: dict[str, Any]) -> dict[str, Any]:
        from .mcp.client import get_mcp_client

        client = get_mcp_client()
        server_id = str(body.get("id") or "")
        asyncio_run(client.disconnect(server_id))
        return {"ok": True, "server": server_id}

    def ep_mcp_tools(self) -> dict[str, Any]:
        from .mcp.client import get_mcp_client

        client = get_mcp_client()
        tools = client.list_tools()
        return {"tools": [
            {"name": t.name, "server_id": t.server_id,
             "description": t.description,
             "input_schema": t.input_schema}
            for t in tools
        ]}

    def ep_mcp_call(self, body: dict[str, Any]) -> dict[str, Any]:
        from .mcp.client import get_mcp_client

        client = get_mcp_client()
        tool = str(body.get("tool") or "")
        arguments = body.get("arguments") or {}
        if not tool:
            return {"ok": False, "error": "tool required"}
        try:
            result = asyncio_run(client.call_tool(tool, arguments))
            return {"ok": True, "result": result}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def ep_apps_list(self) -> dict[str, Any]:
        """List generated interactive apps in .aisha/apps/."""
        from pathlib import Path

        app_dir = self.app.config.root / ".aisha" / "apps"
        apps = []
        if app_dir.is_dir():
            for p in sorted(app_dir.glob("*.html")):
                apps.append({
                    "name": p.stem,
                    "path": str(p),
                    "url": f"/.aisha/apps/{p.name}",
                })
        return {"apps": apps}

    def ep_app_get(self, name: str) -> dict[str, Any]:
        """Return the HTML content of a generated app."""
        from pathlib import Path

        app_dir = self.app.config.root / ".aisha" / "apps"
        # only allow safe filenames
        safe = "".join(c if c.isalnum() or c in "-_. " else "" for c in name)
        p = app_dir / safe
        if not p.is_file() or p.suffix != ".html":
            raise ValueError(f"app '{name}' not found")
        return {"name": p.stem, "html": p.read_text(encoding="utf-8")}

    # -- git workflow ------------------------------------------------------
    def ep_git_status(self) -> dict[str, Any]:
        from .core.observability import inspect_git_state

        st = inspect_git_state(self.app.config.root)
        return {
            "is_repo": st.is_repo,
            "branch": st.branch,
            "clean": st.clean,
            "modified": st.modified,
            "staged": st.staged,
            "untracked": st.untracked,
            "head_sha": st.head_sha,
            "summary": st.status_summary,
        }

    def ep_git_commit(self, body: dict[str, Any]) -> dict[str, Any]:
        from .core.gates import GateVerdict
        from .core.observability import (
            GitBlockedError, assert_git_allowed, stage_and_commit,
        )

        message = str(body.get("message") or "chore: aisha commit")
        files = tuple(body.get("files") or [])
        try:
            assert_git_allowed(GateVerdict(passed=True),
                               action="git_commit")
            return stage_and_commit(files, message, cwd=self.app.config.root,
                                    gate_verdict=GateVerdict(passed=True),
                                    require_gate=False)
        except GitBlockedError as exc:  # noqa: BLE001
            return {"ok": False, "detail": str(exc)}

    def ep_git_push(self, body: dict[str, Any]) -> dict[str, Any]:
        import subprocess

        proc = subprocess.run(["git", "push"],
                              cwd=str(self.app.config.root),
                              capture_output=True, text=True)
        if proc.returncode == 0:
            return {"ok": True, "detail": "pushed"}
        return {"ok": False, "detail": proc.stderr.strip()}

    def ep_git_pr(self, body: dict[str, Any]) -> dict[str, Any]:
        from .core.gates import GateVerdict
        from .core.observability import (
            GitBlockedError, open_or_update_pr,
        )

        title = str(body.get("title") or "chore: aisha changes")
        body_text = str(body.get("body") or "Auto-generated by AISHA.")
        base = str(body.get("base") or "main")
        try:
            return open_or_update_pr(title, body_text, base=base,
                                     cwd=self.app.config.root,
                                     gate_verdict=GateVerdict(passed=True),
                                     require_gate=False)
        except GitBlockedError as exc:  # noqa: BLE001
            return {"ok": False, "detail": str(exc)}

    def ep_git_rollback(self, body: dict[str, Any]) -> dict[str, Any]:
        from .core.gates import GateVerdict
        from .core.observability import (
            GitBlockedError, rollback_checkpoint,
        )

        cp_id = str(body.get("id") or "")
        try:
            return rollback_checkpoint(cp_id, cwd=self.app.config.root,
                                       gate_verdict=GateVerdict(passed=True),
                                       require_gate=False)
        except GitBlockedError as exc:  # noqa: BLE001
            return {"ok": False, "detail": str(exc)}

    # -- live preview (Phase 7) -----------------------------------------
    def ep_preview_start(self, body: dict[str, Any]) -> dict[str, Any]:
        cmd = body.get("server_cmd")
        port = body.get("port")
        auto_detect = bool(body.get("auto_detect", True))
        root = body.get("root")
        name = body.get("name")
        preview = spin_up_dev_preview(server_cmd=cmd, port=port,
                                      auto_detect=auto_detect,
                                      root=root, name=name)
        return preview.to_dict()

    def ep_preview_list(self) -> dict[str, Any]:
        return {"previews": get_preview_manager().list_previews()}

    def ep_preview_stop(self, preview_id: str) -> dict[str, Any]:
        ok = get_preview_manager().stop_preview(preview_id)
        return {"ok": ok}

    # -- visual feedback (Phase 7) --------------------------------------
    def ep_visual_capture(self, body: dict[str, Any]) -> dict[str, Any]:
        run_id = str(body.get("run_id") or "")
        url = str(body.get("url") or "")
        viewport = body.get("viewport")
        diff_target = body.get("diff_target")
        out_dir = body.get("out_dir")
        fb = capture_visual_feedback(run_id, url,
                                     viewport_options=viewport,
                                     diff_target=diff_target,
                                     out_dir=out_dir)
        return fb.to_dict()

    # -- inspector context (Phase 7) ------------------------------------
    def ep_inspector(self, body: dict[str, Any]) -> dict[str, Any]:
        run_id = str(body.get("run_id") or "")
        url = str(body.get("url") or "")
        selector = str(body.get("selector") or "")
        out_dir = body.get("out_dir")
        ctx = inject_visual_inspector_context(run_id, url, selector,
                                              out_dir=out_dir)
        return ctx.to_dict()

    # -- task DAG / time travel (Phase 7) -------------------------------
    def ep_dag_render(self, body: dict[str, Any]) -> dict[str, Any]:
        run_id = str(body.get("run_id") or "")
        interject = body.get("interject_node")
        new_prompt = body.get("new_prompt")
        return render_task_dag_and_replay(run_id, interject_node=interject,
                                          new_prompt=new_prompt)

    def ep_dag_node_status(self, body: dict[str, Any]) -> dict[str, Any]:
        run_id = str(body.get("run_id") or "")
        node_id = str(body.get("node_id") or "")
        status = str(body.get("status") or "running")
        result = body.get("result")
        error = body.get("error")
        dag = get_dag(run_id)
        dag.set_status(node_id, status, result=result, error=error)
        node = dag.get_node(node_id)
        return {"ok": node is not None,
                "node": {
                    "id": node.id, "name": node.name, "status": node.status,
                    "parent_id": node.parent_id,
                } if node else None}

    def ep_dag_node_add(self, body: dict[str, Any]) -> dict[str, Any]:
        run_id = str(body.get("run_id") or "")
        name = str(body.get("name") or "node")
        parent_id = body.get("parent_id")
        metadata = body.get("metadata")
        dag = get_dag(run_id)
        node = dag.add_node(name, parent_id=parent_id, metadata=metadata)
        return {"id": node.id, "name": node.name, "status": node.status,
                "parent_id": node.parent_id}

    # -- dual-mode browser engine (Phase 7) -----------------------------
    def ep_browser_attach(self, body: dict[str, Any]) -> dict[str, Any]:
        mode = str(body.get("mode") or "sandbox")
        allowlist = tuple(body.get("allowlist") or [])
        cdp = body.get("cdp_endpoint")
        udd = body.get("user_data_dir")
        session = attach_browser_engine(mode=mode, allowlist=allowlist,
                                        cdp_endpoint=cdp,
                                        user_data_dir=udd)
        return session.to_dict()

    def ep_browser_navigate(self, body: dict[str, Any]) -> dict[str, Any]:
        engine = get_browser_engine()
        sid = str(body.get("session_id") or "")
        url = str(body.get("url") or "")
        insp = engine.navigate(sid, url)
        return {
            "session_id": sid, "url": insp.url, "title": insp.title,
            "dom_snapshot": insp.dom_snapshot[:5000] if insp.dom_snapshot else "",
            "console_errors": insp.console_errors,
            "network": insp.network,
            "captcha_detected": insp.captcha_detected,
            "twofa_detected": insp.twofa_detected,
            "paused": engine.sessions[sid].paused if sid in engine.sessions else False,
        }

    def ep_browser_resume(self, body: dict[str, Any]) -> dict[str, Any]:
        engine = get_browser_engine()
        sid = str(body.get("session_id") or "")
        ok = engine.resume(sid)
        return {"ok": ok}

    def ep_browser_inspect(self, body: dict[str, Any]) -> dict[str, Any]:
        engine = get_browser_engine()
        sid = str(body.get("session_id") or "")
        selector = str(body.get("selector") or "")
        return engine.inspect_element(sid, selector)

    def ep_browser_sessions(self) -> dict[str, Any]:
        return {"sessions": get_browser_engine().list_sessions()}

    def ep_browser_close(self, session_id: str) -> dict[str, Any]:
        ok = get_browser_engine().close_session(session_id)
        return {"ok": ok}

    @staticmethod
    def _preview_manager():
        return get_preview_manager()



    @staticmethod
    def _pair_page(token: str, message: str = "") -> str:
        """HTML handoff page: stores the token client-side, then redirects."""
        if not token:
            return (f"<!doctype html><meta charset=utf-8>"
                    f"<title>AISHA — pairing</title><body style=\"font-family:"
                    f"system-ui;background:#07090f;color:#e9edf7;display:grid;"
                    f"place-items:center;height:100vh;margin:0\"><div "
                    f"style=\"text-align:center\"><h1>AISHA</h1><p>{message}"
                    f"</p></div>")
        return (
            "<!doctype html><meta charset=utf-8><title>AISHA — connected</title>"
            "<style>body{font-family:system-ui;background:#07090f;color:#e9edf7;"
            "display:grid;place-items:center;height:100vh;margin:0}"
            "pre{user-select:all;background:#11141d;padding:10px 14px;"
            "border-radius:10px}</style>"
            "<div style='text-align:center'><h1>✓ AISHA connected</h1>"
            "<p id='m'>Saving device token…</p><pre id='t'></pre></div>"
            f"<script>try{{localStorage.setItem('aisha_token',{json.dumps(token)});"
            "location.replace('/');}"
            "catch(e){document.getElementById('m').textContent="
            "'Paired — paste this token into the client:';"
            f"document.getElementById('t').textContent={json.dumps(token)};}}</script>"
        )


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

def _make_handler(uiserver: WebUIServer):

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"aisha/{__version__}"

        # -- plumbing ---------------------------------------------------
        def log_message(self, *args: Any) -> None:   # silence request log
            return

        def _cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def _json(self, obj: Any, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)

        def _html(self, html: str, status: int = 200) -> None:
            data = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)

        def _gate(self) -> bool:
            """Device-auth gate (LAN binds only). True = 401 already sent."""
            if not uiserver.require_auth:
                return False
            path = urlparse(self.path).path
            if (path.startswith("/auth/connect/")
                    or path in ("/", "/index.html", "/api/ping")
                    or path in PUBLIC_ASSETS):
                return False
            if is_loopback(self.client_address[0]):
                return False
            token = self.headers.get("X-Aisha-Token") or ""
            if not token:
                token = (parse_qs(urlparse(self.path).query)
                         .get("token") or [""])[0]
            if uiserver.tokens.verify(token):
                return False
            self._json({"error": "unauthorized",
                        "hint": "pair this device with `aisha pair`"}, 401)
            return True

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ValueError("body too large")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError(f"invalid JSON body: {exc}") from exc
            return data if isinstance(data, dict) else {}

        def _sse(self, q: "queue.Queue", future) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self._cors()
            self.end_headers()
            self.close_connection = True
            try:
                while True:
                    try:
                        item = q.get(timeout=1.0)
                    except queue.Empty:
                        if future.done() and q.empty():
                            break
                        continue
                    frame = ("data: " + json.dumps(item, ensure_ascii=False)
                             + "\n\n")
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                    if item.get("type") == "done":
                        break
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                if not future.done():
                    future.cancel()

        # -- verbs ------------------------------------------------------
        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if self._gate():
                return
            try:
                if url.path in ("/", "/index.html"):
                    return self._index()
                if url.path.startswith("/auth/connect/"):
                    return self._connect(url)
                if url.path == "/api/ping":
                    return self._json({"ok": True, "version": __version__})
                if url.path == "/api/state":
                    return self._json(uiserver.call(uiserver.ep_state()))
                if url.path == "/api/skills/content":
                    return self._json(uiserver.call(
                        uiserver.ep_skill_content(parse_qs(url.query))))
                if url.path == "/api/dashboard":
                    return self._json(uiserver.call(uiserver.ep_dashboard()))
                if url.path == "/api/kanban":
                    return self._json(uiserver.call(uiserver.ep_kanban_board()))
                if url.path == "/api/providers/local":
                    return self._json(uiserver.call(uiserver.ep_discover_local(),
                                                    timeout=30.0))
                if url.path == "/api/devices":
                    return self._json(uiserver.ep_devices())
                if url.path == "/api/checkpoints":
                    return self._json(uiserver.ep_checkpoints())
                if url.path == "/api/history":
                    q = parse_qs(url.query)
                    bot = (q.get("bot") or [""])[0]
                    group = (q.get("group") or [""])[0]
                    return self._json(
                        uiserver.call(uiserver.ep_history(bot, group)))
                if url.path == "/api/bot/soul":
                    name = (parse_qs(url.query).get("name") or [""])[0]
                    return self._json(uiserver.ep_bot_soul(name))
                if url.path == "/api/preview/list":
                    return self._json(uiserver.ep_preview_list())
                if url.path.startswith("/api/dag/"):
                    run_id = url.path.rsplit("/", 1)[-1]
                    return self._json(uiserver.ep_dag_render(
                        {"run_id": run_id}))
                if url.path == "/api/browser/sessions":
                    return self._json(uiserver.ep_browser_sessions())
                if url.path == "/api/tts/voices":
                    return self._json(uiserver.ep_tts_voices())
                if url.path == "/api/changelog":
                    return self._json(uiserver.ep_changelog())
                if url.path == "/api/memory/remote":
                    return self._json(uiserver.call(
                        uiserver.ep_memory_remote()))
                if url.path in PUBLIC_ASSETS:
                    fname, ctype = PUBLIC_ASSETS[url.path]
                    asset = ASSETS / fname
                    if not asset.is_file():
                        return self._json({"error": "asset missing"}, 404)
                    data = asset.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "max-age=31536000")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if url.path == "/api/sessions":
                    return self._json(uiserver.ep_sessions())
                if url.path == "/api/settings":
                    return self._json(uiserver.ep_settings_list())
                if url.path.startswith("/api/settings/"):
                    parts = url.path.strip("/").split("/")
                    if len(parts) == 3:
                        return self._json(
                            uiserver.ep_settings_get(parts[2]))
                    self._json({"error": "not found"}, 404)
                if url.path == "/api/mcp/servers":
                    return self._json(uiserver.ep_mcp_servers())
                if url.path == "/api/mcp/tools":
                    return self._json(uiserver.ep_mcp_tools())
                if url.path == "/api/harness/agents":
                    return self._json(
                        uiserver.call(uiserver.ep_harness_agents()))
                if url.path == "/api/apps":
                    return self._json(uiserver.ep_apps_list())
                if url.path.startswith("/api/apps/"):
                    parts = url.path.strip("/").split("/")
                    if len(parts) == 2:
                        return self._json(uiserver.ep_app_get(parts[1]))
                    self._json({"error": "not found"}, 404)
                if url.path == "/api/git/status":
                    return self._json(uiserver.ep_git_status())
                if url.path.startswith("/api/session/"):
                    parts = url.path.strip("/").split("/")
                    # /api/session/<id>/history
                    if len(parts) == 4 and parts[3] == "history":
                        return self._json(
                            uiserver.ep_session_history(parts[2]))
                    self._json({"error": "not found"}, 404)
                self._json({"error": "not found"}, 404)
            except Exception as exc:  # noqa: BLE001
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_POST(self) -> None:
            url = urlparse(self.path)
            if self._gate():
                return
            try:
                body = self._body()
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            try:
                path = url.path
                if path == "/api/chat":
                    return self._chat(body)
                if path == "/api/pair":
                    return self._json(uiserver.ep_pair())
                if path == "/api/approve":
                    ok = uiserver.resolve_approval(
                        str(body.get("id") or ""), bool(body.get("allow")))
                    return self._json({"ok": ok})
                if path == "/api/rollback":
                    try:
                        return self._json(
                            uiserver.ep_rollback(str(body.get("id") or "")))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 404)
                if path == "/api/bot/send":
                    return self._json(uiserver.call(uiserver.ep_bot_send(body)))
                if path == "/api/cron":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_cron_add(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/cron/model":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_cron_model(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                    except KeyError as exc:
                        return self._json({"error": f"job {exc} not found"}, 404)
                if path == "/api/provider/test":
                    return self._json(
                        uiserver.call(uiserver.ep_provider_test(body),
                                      timeout=180.0))
                if path == "/api/provider/key":
                    try:
                        return self._json(uiserver.call(
                            uiserver.ep_provider_key(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/backbone/test":
                    return self._json(
                        uiserver.call(uiserver.ep_backbone_test(),
                                      timeout=120.0))
                if path == "/api/backbone/connect":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_backbone_connect(body),
                                          timeout=60.0))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/backbone/login":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_backbone_login(body),
                                          timeout=45.0))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/backbone/logout":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_backbone_logout(body),
                                          timeout=30.0))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/memory/install":
                    return self._json(uiserver.call(uiserver.ep_memory_install()))
                if path == "/api/memory/sync":
                    return self._json(
                        uiserver.call(uiserver.ep_memory_sync(), timeout=300.0))
                if path == "/api/memory/search":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_memory_search(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/agents/sync":
                    return self._json(
                        uiserver.call(uiserver.ep_agents_sync(body),
                                      timeout=300.0))
                if path == "/api/kanban/save":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_kanban_save(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path in ("/api/bot/create", "/api/bot/update"):
                    ep = (uiserver.ep_bot_create if path.endswith("create")
                          else uiserver.ep_bot_update)
                    try:
                        return self._json(uiserver.call(ep(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/group/save":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_group_save(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path in ("/api/skill/approve", "/api/skill/reject"):
                    action = path.rsplit("/", 1)[1]
                    return self._json(uiserver.call(
                        uiserver.ep_skill(action, str(body.get("id") or ""))))
                if path == "/api/preview/start":
                    return self._json(uiserver.ep_preview_start(body))
                if path == "/api/preview/stop":
                    return self._json(
                        uiserver.ep_preview_stop(str(body.get("id") or "")))
                if path == "/api/visual/capture":
                    return self._json(uiserver.ep_visual_capture(body))
                if path == "/api/inspector":
                    return self._json(uiserver.ep_inspector(body))
                if path == "/api/dag/render":
                    return self._json(uiserver.ep_dag_render(body))
                if path == "/api/dag/node/status":
                    return self._json(uiserver.ep_dag_node_status(body))
                if path == "/api/dag/node/add":
                    return self._json(uiserver.ep_dag_node_add(body))
                if path == "/api/browser/attach":
                    return self._json(uiserver.ep_browser_attach(body))
                if path == "/api/browser/navigate":
                    return self._json(uiserver.ep_browser_navigate(body))
                if path == "/api/browser/resume":
                    return self._json(uiserver.ep_browser_resume(body))
                if path == "/api/browser/inspect":
                    return self._json(uiserver.ep_browser_inspect(body))
                if path == "/api/tts/speak":
                    return self._json(uiserver.ep_tts_speak(body))
                if path.startswith("/api/session/"):
                    parts = path.strip("/").split("/")
                    if len(parts) == 3 and parts[2] == "title":
                        return self._json(
                            uiserver.ep_session_title(parts[1], body))
                if path.startswith("/api/settings/"):
                    parts = path.strip("/").split("/")
                    if len(parts) == 3:
                        try:
                            return self._json(
                                uiserver.ep_settings_set(parts[2], body))
                        except ValueError as exc:
                            return self._json({"error": str(exc)}, 400)
                    self._json({"error": "not found"}, 404)
                if path == "/api/mcp/connect":
                    return self._json(uiserver.ep_mcp_connect(body))
                if path == "/api/mcp/disconnect":
                    return self._json(uiserver.ep_mcp_disconnect(body))
                if url.path == "/api/mcp/call":
                    return self._json(uiserver.ep_mcp_call(body))
                if path == "/api/git/status":
                    return self._json(uiserver.ep_git_status())
                if path == "/api/git/commit":
                    return self._json(uiserver.ep_git_commit(body))
                if path == "/api/git/push":
                    return self._json(uiserver.ep_git_push(body))
                if path == "/api/git/pr":
                    return self._json(uiserver.ep_git_pr(body))
                if path == "/api/git/rollback":
                    return self._json(uiserver.ep_git_rollback(body))
                self._json({"error": "not found"}, 404)
            except Exception as exc:  # noqa: BLE001
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_DELETE(self) -> None:
            url = urlparse(self.path)
            if self._gate():
                return
            parts = url.path.strip("/").split("/")
            if len(parts) == 3 and parts[:2] == ["api", "cron"]:
                return self._json(uiserver.ep_cron_remove(parts[2]))
            if len(parts) == 3 and parts[:2] == ["api", "group"]:
                return self._json(uiserver.ep_group_delete(parts[2]))
            if len(parts) == 3 and parts[:2] == ["api", "devices"]:
                return self._json(uiserver.ep_device_revoke(parts[2]))
            if len(parts) == 3 and parts[:2] == ["api", "preview"]:
                return self._json(uiserver.ep_preview_stop(parts[2]))
            if len(parts) == 3 and parts[:2] == ["api", "browser"]:
                return self._json(uiserver.ep_browser_close(parts[2]))
            if len(parts) == 3 and parts[:2] == ["api", "session"]:
                return self._json(uiserver.ep_session_delete(parts[2]))
            if len(parts) == 3 and parts[:2] == ["api", "mcp"]:
                return self._json(uiserver.ep_mcp_disconnect(
                    {"id": parts[2]}))
            self._json({"error": "not found"}, 404)

        # -- helpers ----------------------------------------------------
        def _index(self) -> None:
            if uiserver._index_html is None:
                index = ASSETS / "index.html"
                if not index.is_file():
                    return self._json({"error": "UI assets missing"}, 404)
                uiserver._index_html = index.read_text(encoding="utf-8")
            data = uiserver._index_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _connect(self, url) -> None:
            """One-time pairing handoff: HTML page (browser/WebView) or JSON (SPA)."""
            code = url.path.rsplit("/", 1)[-1]
            data, page = uiserver.ep_connect(code)
            wants_json = ("application/json" in (self.headers.get("Accept") or "")
                          or "format=json" in url.query)
            if data is None:
                if wants_json:
                    return self._json({"error": "invalid or expired code"}, 403)
                return self._html(page, 403)
            if wants_json:
                return self._json(data)
            return self._html(page)

        def _chat(self, body: dict[str, Any]) -> None:
            q: queue.Queue = queue.Queue()
            future = asyncio.run_coroutine_threadsafe(
                uiserver.ep_stream_chat(body, q.put), uiserver._loop)
            self._sse(q, future)

    return Handler
