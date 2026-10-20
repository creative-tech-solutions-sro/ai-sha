"""OpenCode v2 backbone — drives `opencode serve` over its v2 `/api` surface.

Contract source: docs/audit/opencode.md (dev branch — the v1 paths from older
docs no longer exist):

  health      GET  /api/info                     503 starting · 500 crashed · 200 ready
  session     POST /api/session                  model/agent are session-scoped
  prompt      POST /api/session/{sid}/prompt {"text": …}  → admission only (always async)
  blocking    POST /api/experimental/session/{sid}/wait    → 204 when idle
  transcript  GET  /api/session/{sid}/message?order=asc&limit=200
  permissions GET  /api/session/{sid}/permission  ← `wait` HANGS while one is pending
              POST /api/session/{sid}/permission/{rid}/reply {"decision": …} → 204
  interrupt   POST /api/session/{sid}/interrupt   (always before abandoning a wait)

Auth is a single Basic password (`opencode:<OPENCODE_PASSWORD>`). AISHA
generates one for servers it spawns itself; export OPENCODE_PASSWORD to reuse
an external server (OPENCODE_SERVER_URL).
"""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
import shutil
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..core.events import (
    ErrorEvent,
    Event,
    RunFinished,
    StatusEvent,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    Usage,
    UsageEvent,
)
from .base import BackboneRequest, Health

DEFAULT_PORT = 4097          # avoid colliding with a running TUI server
SPAWN_TIMEOUT = 40.0
WAIT_TIMEOUT = 900.0         # max wall time for one turn

_OUTCOME_REASON = {
    "succeeded": "stop",
    "failed": "error",
    "interrupted": "aborted",
}


class OpenCodeBackbone:
    id = "opencode"
    label = "OpenCode v2 (server)"

    def __init__(self, config):
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._url: str | None = None
        self._owned = False

        bcfg = config.backbones.get("opencode")
        self._command: list[str] = list(bcfg.command) if bcfg and bcfg.command else []
        self._port = int((bcfg.options.get("port") if bcfg else None) or DEFAULT_PORT)
        env_url = os.environ.get("OPENCODE_SERVER_URL") or (
            bcfg.url if bcfg else None)
        self._external_url = env_url.rstrip("/") if env_url else None
        # password: env wins (external servers), otherwise the one we hand to
        # our own spawned server
        self._password = (os.environ.get("OPENCODE_SERVER_PASSWORD")
                          or os.environ.get("OPENCODE_PASSWORD")
                          or secrets.token_urlsafe(18))

    # ------------------------------------------------------------------
    def _auth(self) -> dict[str, str]:
        if not self._password:
            return {}
        token = base64.b64encode(f"opencode:{self._password}".encode()).decode()
        return {"authorization": f"Basic {token}"}

    @property
    def base(self) -> str:
        return self._url or self._external_url or f"http://127.0.0.1:{self._port}"

    # ------------------------------------------------------------------
    async def ensure_server(self) -> None:
        if self._external_url:
            self._url = self._external_url
            return
        if self._proc and self._proc.returncode is None:
            return
        exe = self._find_binary()
        if not exe:
            raise RuntimeError(
                "opencode binary not found on PATH (@opencode/cli), "
                "or set OPENCODE_SERVER_URL")
        if exe.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/c", exe]
        else:
            cmd = [exe]
        cmd += ["serve", "--hostname", "127.0.0.1", "--port", str(self._port)]
        env = {**os.environ, "OPENCODE_PASSWORD": self._password}
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=str(self.config.root),
            env=env,
        )
        self._owned = True
        self._url = f"http://127.0.0.1:{self._port}"

        # GET /api/info: 503 starting · 500 crashed · 200 ready
        deadline = asyncio.get_running_loop().time() + SPAWN_TIMEOUT
        async with httpx.AsyncClient(timeout=3.0) as client:
            while asyncio.get_running_loop().time() < deadline:
                if self._proc.returncode is not None:
                    raise RuntimeError("opencode serve exited during startup")
                try:
                    r = await client.get(f"{self.base}/api/info",
                                         headers=self._auth())
                    if r.status_code == 200:
                        return
                    if r.status_code == 500:
                        raise RuntimeError(
                            f"opencode serve crashed during startup: "
                            f"{r.text[:200]}")
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)
        raise RuntimeError("opencode serve did not become healthy in time")

    def _find_binary(self) -> str | None:
        if self._command:
            return shutil.which(self._command[0]) or self._command[0]
        return shutil.which("opencode")

    # ------------------------------------------------------------------
    async def health(self) -> Health:
        try:
            await self.ensure_server()
        except Exception as exc:  # noqa: BLE001
            return Health(ok=False, detail=str(exc), url=self.base)
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"{self.base}/api/info", headers=self._auth())
                if r.status_code == 200:
                    data = r.json() if r.content else {}
                    return Health(ok=True, version=str(data.get("version", "")),
                                  detail="connected", url=self.base)
                return Health(ok=False, detail=f"/api/info HTTP {r.status_code}",
                              url=self.base)
        except (httpx.HTTPError, ValueError) as exc:
            return Health(ok=False, detail=str(exc), url=self.base)

    # ------------------------------------------------------------------
    async def _post(self, path: str, payload: dict[str, Any],
                    timeout: float = 60.0) -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(f"{self.base}{path}", json=payload,
                                  headers=self._auth())
            if r.status_code >= 400 and r.status_code != 503:
                raise RuntimeError(f"opencode {path}: HTTP {r.status_code}: "
                                   f"{r.text[:300]}")
            return r

    async def _create_session(self, req: BackboneRequest) -> str:
        payload: dict[str, Any] = {
            "title": f"aisha:{req.session_id or 'chat'}",
            "location": {"directory": str(self.config.root)},
        }
        if req.model:
            payload["model"] = _to_oc_model(req.model)
        r = await self._post("/api/session", payload)
        data = r.json() if r.content else {}
        info = data.get("data") or data
        sid = info.get("id") or ""
        if not sid:
            raise RuntimeError(f"no session id in response: {data}")
        return sid

    # -- permissions ----------------------------------------------------
    async def _decide(self, perm: dict[str, Any], ctx: Any) -> str:
        """Approval policy for a pending opencode permission request."""
        mode = getattr(getattr(self.config, "approval", None), "mode", "dangerous")
        if mode == "never":                     # never ask → let tools run
            return "once"
        if ctx is not None:
            approve = getattr(ctx, "approve", None)
            if approve is not None:
                ok = await approve(
                    f"opencode:{perm.get('action') or 'tool'}",
                    {"resources": perm.get("resources") or [],
                     "source": "opencode"})
                return "once" if ok else "reject"
        # "always"/"dangerous" with no interactive context → safe default
        return "reject"

    async def _permission_sweeper(self, oc_session: str, ctx: Any,
                                  stop: asyncio.Event) -> None:
        """`wait` hangs while a permission is pending — sweep + reply."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                while not stop.is_set():
                    try:
                        r = await client.get(
                            f"{self.base}/api/session/{oc_session}/permission",
                            headers=self._auth())
                        pending = (r.json().get("data") or []) if r.content else []
                    except (httpx.HTTPError, ValueError):
                        pending = []
                    for perm in pending:
                        pid = perm.get("id")
                        if not pid:
                            continue
                        decision = await self._decide(perm, ctx)
                        try:
                            await client.post(
                                f"{self.base}/api/session/{oc_session}"
                                f"/permission/{pid}/reply",
                                json={"decision": decision},
                                headers=self._auth())
                        except httpx.HTTPError:
                            continue
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    async def stream(self, req: BackboneRequest) -> AsyncIterator[Event]:
        session_id = req.session_id or "aisha"
        ctx = (req.meta or {}).get("tool_ctx")
        stop = asyncio.Event()
        sweeper: asyncio.Task | None = None
        try:
            await self.ensure_server()
            oc_session = await self._create_session(req)
            yield StatusEvent(f"opencode: session {oc_session} — running…")

            sweeper = asyncio.create_task(
                self._permission_sweeper(oc_session, ctx, stop))

            # blocking wait (204 = idle); bounded so a hung permission can't
            # wedge us — the sweeper replies to those, we interrupt otherwise
            timed_out = False
            async with httpx.AsyncClient(timeout=WAIT_TIMEOUT) as client:
                deadline = asyncio.get_running_loop().time() + WAIT_TIMEOUT
                while asyncio.get_running_loop().time() < deadline:
                    try:
                        r = await client.post(
                            f"{self.base}/api/experimental/session/"
                            f"{oc_session}/wait",
                            headers=self._auth(),
                            timeout=max(1.0, deadline
                                        - asyncio.get_running_loop().time()))
                    except httpx.TimeoutException:
                        timed_out = True
                        break
                    if r.status_code == 204:
                        break
                    if r.status_code == 503:      # service starting — retry
                        await asyncio.sleep(1.0)
                        continue
                    if r.status_code >= 400:
                        raise RuntimeError(
                            f"wait: HTTP {r.status_code}: {r.text[:200]}")
                    break
                else:
                    timed_out = True

                if timed_out:
                    try:
                        await client.post(
                            f"{self.base}/api/session/{oc_session}/interrupt",
                            headers=self._auth(), timeout=10.0)
                    except httpx.HTTPError:
                        pass

                # read the durable transcript (events/SSE are volatile)
                try:
                    r = await client.get(
                        f"{self.base}/api/session/{oc_session}/message",
                        params={"order": "asc", "limit": 200},
                        headers=self._auth(), timeout=30.0)
                    messages = (r.json().get("data") or []) if r.content else []
                except (httpx.HTTPError, ValueError) as exc:
                    raise RuntimeError(f"transcript read failed: {exc}") from exc

            stop.set()
            async for ev in _fold_messages(messages, session_id, timed_out):
                yield ev

        except Exception as exc:  # noqa: BLE001
            yield ErrorEvent(f"opencode backbone: {exc}")
            yield RunFinished(reason="error", session_id=session_id)
        finally:
            stop.set()
            if sweeper is not None:
                sweeper.cancel()

    # ------------------------------------------------------------------
    async def aclose(self) -> None:
        # v2 has no /instance/dispose — terminate the process we own
        if not self._owned or not self._proc:
            return
        try:
            self._proc.terminate()
            await asyncio.wait_for(self._proc.wait(), timeout=5)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
        self._owned = False
        self._proc = None


# ---------------------------------------------------------------------------
async def _fold_messages(messages: list[dict[str, Any]], session_id: str,
                         timed_out: bool):
    """Assistant content[] + the `idle` outcome → AISHA events."""
    emitted_text = False
    outcome = ""
    in_tokens = out_tokens = 0

    for msg in messages:
        mtype = msg.get("type")
        if mtype == "idle":
            outcome = str(msg.get("outcome") or outcome)
            continue
        if mtype != "assistant":
            continue
        tokens = msg.get("tokens") or {}
        in_tokens += int((tokens.get("input") or {}).get("total") or 0)
        out_tokens += int((tokens.get("output") or {}).get("total") or 0)
        for item in msg.get("content") or []:
            itype = item.get("type")
            if itype == "text":
                text = item.get("text") or ""
                if text:
                    emitted_text = True
                    yield TextDelta(text)
            elif itype == "tool":
                state = item.get("state") or {}
                name = item.get("name") or "tool"
                tid = str(item.get("id") or name)
                arguments = state.get("input") if isinstance(
                    state.get("input"), dict) else {}
                status = str(state.get("status") or "completed")
                yield ToolCallStarted(id=tid, name=name, arguments=arguments)
                parts: list[str] = []
                for block in state.get("content") or []:
                    if isinstance(block, dict) and isinstance(
                            block.get("text"), str):
                        parts.append(block["text"])
                if state.get("error"):
                    parts.append(str(state["error"]))
                yield ToolCallFinished(
                    id=tid, name=name, arguments=arguments,
                    result="\n".join(parts)[:4000],
                    is_error=status == "error",
                )

    if in_tokens or out_tokens:
        yield UsageEvent(Usage(input_tokens=in_tokens, output_tokens=out_tokens))

    if not emitted_text:
        yield TextDelta("(opencode returned no text)")

    if timed_out:
        yield ErrorEvent("opencode: turn timed out — interrupted and truncated")

    reason = _OUTCOME_REASON.get(outcome, "error" if timed_out else "stop")
    yield RunFinished(reason=reason, session_id=session_id)


# ---------------------------------------------------------------------------
def _to_oc_model(ref: str) -> str:
    """'provider:model' → 'provider/model' (opencode format)."""
    head, sep, tail = ref.partition(":")
    if sep and "/" not in head and "/" in tail:
        return f"{head}/{tail}"
    return ref


def _summarize(output: Any, limit: int = 4000) -> str:
    if output is None:
        return ""
    text = output if isinstance(output, str) else str(output)
    return text if len(text) <= limit else text[:limit] + "…[truncated]"
