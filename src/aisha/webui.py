"""AISHA desktop client — local web UI + JSON/SSE API server.

Zero new dependencies: a stdlib threading HTTP server bridged into a private
asyncio loop where the real AISHA machinery (AgentLoop, BotManager, cron,
backbones) runs. The UI is a self-contained single-page app served from
``assets/webui/``.

    aisha serve     # http://127.0.0.1:8756 + browser/app window
    aisha desktop   # chromeless desktop window (Edge --app mode on Windows)

API (JSON; loopback-only bind on 127.0.0.1, CORS-open, no auth):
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
import shutil
import subprocess
import sys
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import __version__
from .backbones.base import BackboneRequest
from .core.events import (
    ErrorEvent,
    ModelComplete,
    RunFinished,
    RunStarted,
    StatusEvent,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    UsageEvent,
)
from .tools.registry import ToolContext

ASSETS = Path(__file__).parent / "assets" / "webui"
DEFAULT_PORT = 8756
MAX_BODY = 1 << 20              # 1 MiB request cap
APPROVAL_TIMEOUT = 180.0        # seconds a pending approval blocks a turn


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def event_to_dict(ev: Any) -> dict[str, Any] | None:
    """Map an AISHA core event to the UI's JSON protocol (None = skip)."""
    if isinstance(ev, TextDelta):
        return {"type": "text", "text": ev.text}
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
                 port: int = DEFAULT_PORT):
        self.app = app
        self.host = host
        self.port = port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._httpd: ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._approvals: dict[str, dict[str, Any]] = {}
        self._index_html: str | None = None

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
        return f"http://{self.host}:{self.port}"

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
        app = self.app
        return ToolContext(
            config=app.config, cwd=app.config.root, bot=bot, interactive=True,
            approve=approve, db=app.db, manager=app.manager, cron=app.cron,
            skills=app.skills, extra={"thread_id": thread},
        )

    # -- endpoints (coroutines run on the AISHA loop) -------------------
    async def ep_state(self) -> dict[str, Any]:
        app = self.app
        cfg = app.config
        providers = []
        for p in app.providers.enabled():
            providers.append({
                "id": p.id, "name": p.name, "api": p.api, "free": p.free_tier,
                "key_env": p.api_key_env or "", "key": bool(p.key_present),
                "models": len(p.models), "key_url": p.key_url or "",
            })
        models = [{"ref": f"{p.id}:{m.id}", "provider": p.id, "id": m.id,
                   "free": bool(m.free), "ctx": m.context}
                  for p, m in app.providers.list_models()]
        routes: dict[str, str] = {}
        for task, bb in (cfg.router or {}).items():
            routes.setdefault(bb, []).append(task)
        backbones = [{"id": b.id, "label": b.label,
                      "routes": routes.get(b.id, [])}
                     for b in app.router().backbones.values()]
        keys = sum(1 for p in app.providers.enabled() if p.key_present)
        return {
            "version": __version__,
            "root": str(cfg.root),
            "default_model": f"{cfg.default_provider}:{cfg.default_model}",
            "approval": cfg.approval.mode,
            "keys": keys,
            "providers": providers,
            "models": models,
            "bots": app.manager.available(),
            "cron": app.cron.jobs(),
            "tasks": app.db.list_tasks(),
            "skills": [{"id": s.id, "scope": s.scope, "desc": s.summary()}
                       for s in app.skills.scan() if not s.draft],
            "drafts": [{"id": s.id, "desc": s.summary()}
                       for s in app.skills.drafts()],
            "backbones": backbones,
        }

    async def ep_history(self, bot: str) -> dict[str, Any]:
        app = self.app
        sid = app.db.get_or_create_session(bot, "dm")
        return {"messages": [{"role": m["role"], "content": m["content"]}
                             for m in app.db.history(sid)]}

    async def ep_stream_chat(self, body: dict[str, Any], emit) -> None:
        app = self.app
        prompt = str(body.get("prompt") or "").strip()
        bot = str(body.get("bot") or "").lstrip("@")
        backbone = str(body.get("backbone") or "native")
        model = body.get("model") or None
        auto = bool(body.get("auto_approve"))
        thread = "dm"

        if not prompt:
            emit({"type": "error", "message": "empty prompt"})
            emit({"type": "done"})
            return

        approve = self._make_approve(emit, auto)
        ctx = self._tool_ctx(bot, thread, approve)
        try:
            if bot:
                events = app.manager.run_turn(
                    bot, prompt, thread=thread, approve=approve,
                    interactive=True, model_ref=model)
            elif backbone != "native":
                sid = app.db.get_or_create_session("", thread)
                events = app.router().stream(
                    BackboneRequest(
                        prompt=prompt, session_id=sid, model=model,
                        system=app.system_prompt(),
                        meta={"tool_ctx": ctx}),
                    hint=None if backbone == "auto" else backbone)
            else:
                sid = app.db.get_or_create_session("", thread)
                events = app.loop.run(
                    session_id=sid, user_input=prompt,
                    system=app.system_prompt(), model_ref=model,
                    tool_ctx=ctx, backbone="native")
            async for ev in events:
                d = event_to_dict(ev)
                if d:
                    emit(d)
        except Exception as exc:  # noqa: BLE001
            emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            emit({"type": "done"})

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
            deliver_to=str(body.get("deliver") or "cli"))
        return {"job": job}

    def ep_cron_remove(self, job_id: str) -> dict[str, Any]:
        return {"removed": bool(self.app.cron.remove(job_id))}

    async def ep_provider_test(self, body: dict[str, Any]) -> dict[str, Any]:
        from .providers.health import test_all
        results = await test_all(self.app.providers, self.app.llm, None,
                                 free_only=bool(body.get("free_only")))
        return {"results": [
            {"provider": r.provider, "model": r.model, "status": r.status,
             "ok": bool(r.ok), "ms": r.latency_ms, "error": r.error}
            for r in results]}

    async def ep_backbone_test(self) -> dict[str, Any]:
        router = self.app.router()
        out = []
        for name, bb in router.backbones.items():
            try:
                h = await bb.health()
                out.append({"id": name, "ok": bool(h.ok),
                            "version": h.version, "detail": h.detail[:200]})
            except Exception as exc:  # noqa: BLE001
                out.append({"id": name, "ok": False, "version": "",
                            "detail": f"{type(exc).__name__}: {exc}"[:200]})
        return {"results": out}

    async def ep_skill(self, action: str, skill_id: str) -> dict[str, Any]:
        if action == "approve":
            path = self.app.skills.approve(skill_id)
            return {"ok": bool(path), "path": str(path) if path else ""}
        if self.app.skills.reject(skill_id):
            return {"ok": True}
        return {"ok": False}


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
            try:
                if url.path in ("/", "/index.html"):
                    return self._index()
                if url.path == "/api/ping":
                    return self._json({"ok": True, "version": __version__})
                if url.path == "/api/state":
                    return self._json(uiserver.call(uiserver.ep_state()))
                if url.path == "/api/history":
                    bot = (parse_qs(url.query).get("bot") or [""])[0]
                    return self._json(
                        uiserver.call(uiserver.ep_history(bot)))
                self._json({"error": "not found"}, 404)
            except Exception as exc:  # noqa: BLE001
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_POST(self) -> None:
            url = urlparse(self.path)
            try:
                body = self._body()
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            try:
                path = url.path
                if path == "/api/chat":
                    return self._chat(body)
                if path == "/api/approve":
                    ok = uiserver.resolve_approval(
                        str(body.get("id") or ""), bool(body.get("allow")))
                    return self._json({"ok": ok})
                if path == "/api/bot/send":
                    return self._json(uiserver.call(uiserver.ep_bot_send(body)))
                if path == "/api/cron":
                    try:
                        return self._json(
                            uiserver.call(uiserver.ep_cron_add(body)))
                    except ValueError as exc:
                        return self._json({"error": str(exc)}, 400)
                if path == "/api/provider/test":
                    return self._json(
                        uiserver.call(uiserver.ep_provider_test(body),
                                      timeout=180.0))
                if path == "/api/backbone/test":
                    return self._json(
                        uiserver.call(uiserver.ep_backbone_test(),
                                      timeout=120.0))
                if path in ("/api/skill/approve", "/api/skill/reject"):
                    action = path.rsplit("/", 1)[1]
                    return self._json(uiserver.call(
                        uiserver.ep_skill(action, str(body.get("id") or ""))))
                self._json({"error": "not found"}, 404)
            except Exception as exc:  # noqa: BLE001
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_DELETE(self) -> None:
            url = urlparse(self.path)
            parts = url.path.strip("/").split("/")
            if len(parts) == 3 and parts[:2] == ["api", "cron"]:
                return self._json(uiserver.ep_cron_remove(parts[2]))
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

        def _chat(self, body: dict[str, Any]) -> None:
            q: queue.Queue = queue.Queue()
            future = asyncio.run_coroutine_threadsafe(
                uiserver.ep_stream_chat(body, q.put), uiserver._loop)
            self._sse(q, future)

    return Handler
