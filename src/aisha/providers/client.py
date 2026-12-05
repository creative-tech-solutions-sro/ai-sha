"""Unified LLM client.

Two API modes (per provider catalog `api` field):
  * "openai"     — /chat/completions (covers OpenAI-compatible endpoints:
                   Nvidia NIM, OpenRouter, Groq, Cerebras, Gemini, Mistral,
                   Together, HF, Ollama, xAI, Nous, ...)
  * "anthropic"  — /v1/messages

Streaming yields events from aisha.core.events and always terminates with
ModelComplete(response).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..core.events import (
    Event,
    ModelComplete,
    ModelResponse,
    TextDelta,
    ToolCall,
    Usage,
    UsageEvent,
)
from .registry import ProviderError, ProviderRegistry, ResolvedModel

RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}
MAX_RETRIES = 3


class LLMClient:
    def __init__(self, registry: ProviderRegistry, timeout: float = 300.0):
        self.registry = registry
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------
    async def complete(
        self,
        resolved: ResolvedModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ModelResponse:
        """Blocking single-shot completion (also used by health checks)."""
        resp = await self._request_json(resolved, messages, tools,
                                        temperature=temperature, max_tokens=max_tokens,
                                        stream=False)
        if resolved.provider.api == "anthropic":
            return _parse_anthropic_complete(resp, resolved)
        return _parse_openai_complete(resp, resolved)

    async def stream(
        self,
        resolved: ResolvedModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[Event]:
        """Stream a completion; yields TextDelta/UsageEvent + final ModelComplete."""
        if resolved.provider.api == "anthropic":
            async for ev in self._stream_anthropic(resolved, messages, tools,
                                                   temperature=temperature,
                                                   max_tokens=max_tokens):
                yield ev
        else:
            async for ev in self._stream_openai(resolved, messages, tools,
                                                temperature=temperature,
                                                max_tokens=max_tokens):
                yield ev

    # ------------------------------------------------------------------
    # HTTP plumbing with retry
    # ------------------------------------------------------------------

    def _headers(self, resolved: ResolvedModel) -> dict[str, str]:
        key = self.registry.require_key(resolved)
        p = resolved.provider
        if p.api == "anthropic":
            return {"x-api-key": key, "anthropic-version": "2023-06-01",
                    "content-type": "application/json"}
        headers = {"content-type": "application/json"}
        if key and not p.local:
            headers["authorization"] = f"Bearer {key}"
        return headers

    def _url(self, resolved: ResolvedModel) -> str:
        base = resolved.provider.effective_base_url.rstrip("/")
        if resolved.provider.api == "anthropic":
            return f"{base}/v1/messages"
        return f"{base}/chat/completions"

    def _payload(
        self,
        resolved: ResolvedModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        stream: bool,
        temperature: float | None,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        p = resolved.provider
        if p.api == "anthropic":
            system, msgs = _to_anthropic_messages(messages)
            payload: dict[str, Any] = {"model": resolved.model.id, "messages": msgs}
            if system:
                payload["system"] = system
            payload["max_tokens"] = max_tokens or 8192
            if tools:
                payload["tools"] = [
                    {"name": t["name"],
                     "description": t.get("description", ""),
                     "input_schema": t.get("parameters", {"type": "object", "properties": {}})}
                    for t in tools
                ]
            if stream:
                payload["stream"] = True
            if temperature is not None:
                payload["temperature"] = temperature
            return payload

        payload = {"model": resolved.model.id,
                   "messages": _sanitize_openai_messages(messages),
                   "stream": stream}
        if tools:
            payload["tools"] = [
                {"type": "function",
                 "function": {"name": t["name"],
                              "description": t.get("description", ""),
                              "parameters": t.get("parameters", {"type": "object", "properties": {}})}}
                for t in tools
            ]
            payload["tool_choice"] = "auto"
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return payload

    async def _post(self, resolved: ResolvedModel, payload: dict[str, Any]) -> httpx.Response:
        url = self._url(resolved)
        headers = self._headers(resolved)
        last_err: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                req = self._http.build_request("POST", url, json=payload, headers=headers)
                resp = await self._http.send(req, stream=True)
                if resp.status_code in RETRY_STATUS:
                    await resp.aread()
                    body = resp.text[:300]
                    await resp.aclose()
                    last_err = ProviderError(f"HTTP {resp.status_code}: {body}")
                    await asyncio.sleep(min(2 ** attempt, 15))
                    continue
                if resp.status_code >= 400:
                    await resp.aread()
                    body = resp.text[:500]
                    await resp.aclose()
                    raise ProviderError(
                        f"{resolved.provider.name} HTTP {resp.status_code}: {body}")
                return resp
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_err = exc
                await asyncio.sleep(min(2 ** attempt, 15))
        raise ProviderError(f"Request to {resolved.provider.name} failed: {last_err}")

    async def _request_json(self, resolved, messages, tools, *, temperature, max_tokens,
                            stream: bool) -> dict[str, Any]:
        payload = self._payload(resolved, messages, tools, stream, temperature, max_tokens)
        resp = await self._post(resolved, payload)
        try:
            return await resp.aread() and json.loads(resp.content)
        finally:
            await resp.aclose()

    # ------------------------------------------------------------------
    # OpenAI-compatible streaming
    # ------------------------------------------------------------------

    async def _stream_openai(self, resolved, messages, tools, *, temperature,
                             max_tokens) -> AsyncIterator[Event]:
        payload = self._payload(resolved, messages, tools, True, temperature, max_tokens)
        resp = await self._post(resolved, payload)

        text_parts: list[str] = []
        acc: dict[int, dict[str, str]] = {}   # index -> {id, name, args}
        usage = Usage()
        finish = "stop"

        try:
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue

                u = chunk.get("usage")
                if u:
                    usage.input_tokens = u.get("prompt_tokens", 0) or 0
                    usage.output_tokens = u.get("completion_tokens", 0) or 0

                for choice in chunk.get("choices", []):
                    delta = choice.get("delta") or {}
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
                    if content := delta.get("content"):
                        text_parts.append(content)
                        yield TextDelta(content)
                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        slot = acc.setdefault(idx, {"id": "", "name": "", "args": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["args"] += fn["arguments"]
        finally:
            await resp.aclose()

        tool_calls = _finish_tool_calls(acc)
        if usage.total:
            yield UsageEvent(usage)
        yield ModelComplete(ModelResponse(
            text="".join(text_parts),
            tool_calls=tool_calls,
            finish_reason=finish,
            usage=usage,
            model=resolved.model.id,
        ))

    # ------------------------------------------------------------------
    # Anthropic streaming
    # ------------------------------------------------------------------

    async def _stream_anthropic(self, resolved, messages, tools, *, temperature,
                                max_tokens) -> AsyncIterator[Event]:
        payload = self._payload(resolved, messages, tools, True, temperature, max_tokens)
        resp = await self._post(resolved, payload)

        text_parts: list[str] = []
        usage = Usage()
        finish = "stop"
        blocks: dict[int, dict[str, Any]] = {}

        try:
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                try:
                    ev = json.loads(data)
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type")
                if etype == "message_start":
                    usage.input_tokens = (ev.get("message") or {}).get("usage", {}) \
                        .get("input_tokens", 0) or 0
                elif etype == "content_block_start":
                    idx = ev.get("index", 0)
                    block = ev.get("content_block") or {}
                    blocks[idx] = {"type": block.get("type"),
                                   "id": block.get("id", ""),
                                   "name": block.get("name", ""),
                                   "args": ""}
                    if block.get("type") == "text" and block.get("text"):
                        text_parts.append(block["text"])
                        yield TextDelta(block["text"])
                elif etype == "content_block_delta":
                    idx = ev.get("index", 0)
                    delta = ev.get("delta") or {}
                    if delta.get("type") == "text_delta":
                        piece = delta.get("text", "")
                        text_parts.append(piece)
                        yield TextDelta(piece)
                    elif delta.get("type") == "input_json_delta":
                        block = blocks.setdefault(idx, {"type": "tool_use", "id": "",
                                                        "name": "", "args": ""})
                        block["args"] += delta.get("partial_json", "")
                elif etype == "message_delta":
                    usage.output_tokens = (ev.get("usage") or {}) \
                        .get("output_tokens", 0) or 0
                    if sr := (ev.get("delta") or {}).get("stop_reason"):
                        finish = _map_anthropic_stop(sr)
                elif etype == "error":
                    err = ev.get("error") or {}
                    raise ProviderError(f"Anthropic stream error: {err}")
        finally:
            await resp.aclose()

        tool_calls: list[ToolCall] = []
        for i in sorted(blocks):
            b = blocks[i]
            if b["type"] != "tool_use":
                continue
            raw = b["args"].strip() or "{}"
            try:
                args = json.loads(raw)
            except json.JSONDecodeError:
                args = {"_raw": raw}
            tool_calls.append(ToolCall(id=b["id"], name=b["name"],
                                       arguments=args if isinstance(args, dict) else {},
                                       raw_arguments=raw))

        if usage.total:
            yield UsageEvent(usage)
        yield ModelComplete(ModelResponse(
            text="".join(text_parts),
            tool_calls=tool_calls,
            finish_reason=finish,
            usage=usage,
            model=resolved.model.id,
        ))


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _finish_tool_calls(acc: dict[int, dict[str, str]]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for idx in sorted(acc):
        slot = acc[idx]
        if not slot["name"]:
            continue
        raw = slot["args"].strip() or "{}"
        try:
            args = json.loads(raw)
        except json.JSONDecodeError:
            args = {"_raw": raw}
        calls.append(ToolCall(
            id=slot["id"] or f"call_{idx}",
            name=slot["name"],
            arguments=args if isinstance(args, dict) else {},
            raw_arguments=raw,
        ))
    return calls


def _parse_openai_complete(resp: dict, resolved: ResolvedModel) -> ModelResponse:
    choices = resp.get("choices") or [{}]
    choice = choices[0]
    msg = choice.get("message") or {}
    calls: list[ToolCall] = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw)
        except json.JSONDecodeError:
            args = {"_raw": raw}
        calls.append(ToolCall(id=tc.get("id", ""), name=fn.get("name", ""),
                              arguments=args if isinstance(args, dict) else {},
                              raw_arguments=raw))
    u = resp.get("usage") or {}
    return ModelResponse(
        text=msg.get("content") or "",
        tool_calls=calls,
        finish_reason=choice.get("finish_reason") or "stop",
        usage=Usage(u.get("prompt_tokens", 0) or 0, u.get("completion_tokens", 0) or 0),
        model=resolved.model.id,
    )


def _parse_anthropic_complete(resp: dict, resolved: ResolvedModel) -> ModelResponse:
    text_parts: list[str] = []
    calls: list[ToolCall] = []
    for block in resp.get("content") or []:
        if block.get("type") == "text":
            text_parts.append(block.get("text", ""))
        elif block.get("type") == "tool_use":
            inp = block.get("input") or {}
            calls.append(ToolCall(id=block.get("id", ""), name=block.get("name", ""),
                                  arguments=inp if isinstance(inp, dict) else {},
                                  raw_arguments=json.dumps(inp)))
    u = resp.get("usage") or {}
    return ModelResponse(
        text="".join(text_parts),
        tool_calls=calls,
        finish_reason=_map_anthropic_stop(resp.get("stop_reason") or "end_turn"),
        usage=Usage(u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0),
        model=resolved.model.id,
    )


def _map_anthropic_stop(sr: str) -> str:
    return {"tool_use": "tool_calls", "end_turn": "stop",
            "max_tokens": "length", "stop_sequence": "stop"}.get(sr, sr)


# roles accepted by OpenAI-compatible APIs — anything else (e.g. our
# internal `thinking` traces stored in chat history) must never be sent:
# providers like Nvidia NIM reject unknown role variants with HTTP 400
_OPENAI_ROLES = frozenset(
    {"system", "developer", "user", "assistant", "tool", "function"})


def _sanitize_openai_messages(
        messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop messages whose role the provider API would reject (thinking…)."""
    return [m for m in messages if m.get("role") in _OPENAI_ROLES]


def _to_anthropic_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict]]:
    """Convert OpenAI-style messages (incl. role=system/tool) to Anthropic."""
    system_parts: list[str] = []
    out: list[dict] = []

    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role not in ("system", "developer", "user", "assistant", "tool"):
            continue          # internal roles (thinking…) — never forwarded
        if role in ("system", "developer"):
            if isinstance(content, str):
                system_parts.append(content)
            continue

        if role == "tool":
            block = {"type": "tool_result", "tool_use_id": m.get("tool_call_id", ""),
                     "content": content if isinstance(content, str) else json.dumps(content)}
            if out and isinstance(out[-1].get("content"), list) and \
               out[-1]["content"] and out[-1]["content"][0].get("type") == "tool_result" \
               and out[-1]["role"] == "user":
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue

        if role == "assistant":
            blocks: list[dict] = []
            if content:
                blocks.append({"type": "text", "text": content if isinstance(content, str)
                               else json.dumps(content)})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                raw = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    args = {}
                blocks.append({"type": "tool_use", "id": tc.get("id", ""),
                               "name": fn.get("name", ""), "input": args})
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            out.append({"role": "assistant", "content": blocks})
            continue

        # user
        if isinstance(content, list):
            out.append({"role": "user", "content": content})
        else:
            out.append({"role": "user", "content": content if isinstance(content, str)
                        else json.dumps(content)})

    return "\n\n".join(system_parts), out
