"""Odysseus backbone — talks to a running Odysseus workspace over HTTP.

Confirmed contract (docs/audit/odysseus.md):

  * `POST /api/v1/chat` — blocking JSON, **token-only**, simplest backbone route.
        Authorization: Bearer ody_… (scope "chat"; mint via Settings → API
        tokens or POST /api/tokens). Cookies are rejected on this route.
        {"message":"…","session":"<uuid>","model":"<optional>"}
        → {"response":"…","session_id":"<uuid>"}   # reuse the session id
        Plain llm_call — no tools/memory/web (use /api/chat_stream for the
        full agent; needs a cookie session, so not used here).
  * `GET /api/health` — auth-exempt liveness; `GET /api/version` too.
  * Default port **7011** (the Windows launcher defaults to 7000 — pitfall).
  * No OpenAI-compatible server exists on Odysseus itself.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..core.events import (
    ErrorEvent,
    Event,
    RunFinished,
    StatusEvent,
    TextDelta,
)
from .base import BackboneRequest, Health

DEFAULT_URL = "http://127.0.0.1:7011"


class OdysseusBackbone:
    id = "odysseus"
    label = "Odysseus workspace (service)"

    def __init__(self, config):
        self.config = config
        bcfg = config.backbones.get("odysseus")
        self._url = (os.environ.get("ODYSSEUS_URL")
                     or (bcfg.url if bcfg else None)
                     or DEFAULT_URL).rstrip("/")
        self._key = (os.environ.get("ODYSSEUS_API_KEY")
                     or os.environ.get("ODYSSEUS_TOKEN", ""))
        self._session: str | None = None    # reused across calls (uuid)

    def _headers(self) -> dict[str, str]:
        h = {"content-type": "application/json"}
        if self._key:
            h["authorization"] = f"Bearer {self._key}"
        return h

    # ------------------------------------------------------------------
    async def health(self) -> Health:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            detail = ""
            for path in ("/api/health", "/api/version"):
                try:
                    r = await client.get(f"{self._url}{path}",
                                         headers=self._headers())
                except httpx.HTTPError as exc:
                    detail = str(exc)
                    continue
                if r.status_code == 200:
                    version = ""
                    try:
                        data = r.json()
                        if isinstance(data, dict):
                            version = str(data.get("version") or "")
                    except ValueError:
                        pass
                    return Health(ok=True, version=version,
                                  detail=f"HTTP 200 at {path}", url=self._url)
                detail = f"{path}: HTTP {r.status_code}"
        return Health(
            ok=False,
            detail=f"unreachable at {self._url} ({detail}) — start it "
                   f"(docker compose up, or launch-windows.ps1 — note the "
                   f"Windows launcher defaults to port 7000 while the app "
                   f"default is 7011)",
            url=self._url)

    # ------------------------------------------------------------------
    def _payloads(self, req: BackboneRequest) -> list[tuple[str, dict[str, Any]]]:
        """Ordered attempts: v1 (with model) → v1 (without) → legacy chat."""
        v1: dict[str, Any] = {"message": req.prompt}
        if self._session:
            v1["session"] = self._session
        if req.model:
            v1["model"] = _model_only(req.model)
        payloads: list[tuple[str, dict[str, Any]]] = [("/api/v1/chat", dict(v1))]
        if "model" in v1:
            without = dict(v1)
            without.pop("model")
            payloads.append(("/api/v1/chat", without))
        # legacy fallback (cookie-session deployments)
        payloads.append(("/api/chat", {"message": req.prompt}))
        return payloads

    async def _chat(self, client: httpx.AsyncClient,
                    req: BackboneRequest) -> tuple[str, str]:
        """Returns (route_used, reply_text); raises on total failure."""
        last_err = ""
        auth_hint = ""
        for path, payload in self._payloads(req):
            try:
                r = await client.post(f"{self._url}{path}", json=payload,
                                      headers=self._headers())
            except httpx.HTTPError as exc:
                last_err = str(exc)
                continue
            if r.status_code in (401, 403):
                auth_hint = (
                    "auth failed — set ODYSSEUS_API_KEY to a token with the "
                    "'chat' scope (Settings → API tokens, or POST /api/tokens; "
                    "raw token looks like ody_…)")
                last_err = f"{path}: HTTP {r.status_code}"
                continue
            if r.status_code == 404:
                last_err = f"{path} not found"
                continue
            if r.status_code >= 400:
                # a stale/foreign session id can 4xx — drop it and retry once
                if self._session and self._session in str(payload):
                    self._session = None
                    payload.pop("session", None)
                    try:
                        r2 = await client.post(f"{self._url}{path}",
                                               json=payload,
                                               headers=self._headers())
                        if r2.status_code < 400:
                            r = r2
                        else:
                            last_err = f"{path}: HTTP {r2.status_code}: {r2.text[:200]}"
                            continue
                    except httpx.HTTPError as exc:
                        last_err = str(exc)
                        continue
                else:
                    last_err = f"{path}: HTTP {r.status_code}: {r.text[:200]}"
                    continue
            try:
                data = r.json()
            except ValueError:
                last_err = f"{path}: non-JSON response"
                continue
            if isinstance(data, dict) and isinstance(data.get("session_id"), str):
                self._session = data["session_id"]
            text = _extract_reply(data)
            if text:
                return path, text
            last_err = f"{path}: no reply field found"
        raise RuntimeError((auth_hint + " — " if auth_hint else "") +
                           (last_err or "no chat route responded"))

    # ------------------------------------------------------------------
    async def stream(self, req: BackboneRequest) -> AsyncIterator[Event]:
        session_id = req.session_id or "aisha"
        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                yield StatusEvent(f"odysseus: {self._url} — running prompt…")
                route, text = await self._chat(client, req)
                yield StatusEvent(f"odysseus: {route} ok")
                yield TextDelta(text)
            yield RunFinished(reason="stop", session_id=session_id)
        except Exception as exc:  # noqa: BLE001
            yield ErrorEvent(
                f"odysseus backbone: {exc} — is the workspace running? "
                f"(set ODYSSEUS_URL / see docs/audit/odysseus.md)")
            yield RunFinished(reason="error", session_id=session_id)

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
def _model_only(ref: str) -> str:
    """'nvidia_nim:meta/llama-3.3-70b-instruct' → 'meta/llama-3.3-70b-instruct'."""
    head, sep, tail = ref.partition(":")
    if sep and head and "/" not in head and tail:
        return tail
    return ref


def _extract_reply(data: Any) -> str:
    if isinstance(data, str):
        return data.strip()
    if not isinstance(data, dict):
        return ""
    for key in ("response", "reply", "answer", "content", "text", "message"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            inner = val.get("content") or val.get("text")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    # OpenAI-shaped proxies
    try:
        choice = data["choices"][0]
        msg = choice.get("message") or choice
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    except (KeyError, IndexError, TypeError):
        pass
    return ""
