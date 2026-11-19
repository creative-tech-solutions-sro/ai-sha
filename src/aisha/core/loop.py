"""The AISHA agent loop.

One user turn =
  load history → [compress] → stream model → run tool calls → repeat
until the model stops or max_iterations is hit. All progress is surfaced as
events; everything is persisted to the session store.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

from ..config import AishaConfig
from ..providers.client import LLMClient
from ..providers.registry import ProviderError, ProviderRegistry
from ..tools.registry import ToolContext, ToolRegistry
from .compression import compress, needs_compression
from .events import (
    Event,
    ModelComplete,
    RunFinished,
    RunStarted,
    StatusEvent,
    ErrorEvent,
    ThinkingEvent,
    ToolCallFinished,
    ToolCallStarted,
)


class AgentLoop:
    def __init__(
        self,
        config: AishaConfig,
        providers: ProviderRegistry,
        llm: LLMClient,
        tools: ToolRegistry,
        db: Any,
    ):
        self.config = config
        self.providers = providers
        self.llm = llm
        self.tools = tools
        self.db = db

    def _fallback_chain(self, primary: str | None) -> list[str]:
        """Failover candidates: config `core.fallback`, minus the primary."""
        fallback = getattr(self.config, "fallback", None) or []
        return [ref for ref in fallback if ref and ref != primary]

    # ------------------------------------------------------------------
    async def run(
        self,
        *,
        session_id: str,
        user_input: str,
        system: str,
        model_ref: str | None = None,
        tool_ctx: ToolContext | None = None,
        allowed: list[str] | None = None,
        denied: list[str] | None = None,
        backbone: str = "native",
        bot: str = "",
        max_iterations: int | None = None,
        persist: bool = True,
        temperature: float | None = None,
    ) -> AsyncIterator[Event]:
        """Run one user turn; yields events, terminates with RunFinished."""
        if tool_ctx is None:
            from ..hooks import tool_extras
            tool_ctx = ToolContext(config=self.config, cwd=self.config.root,
                                   extra=tool_extras(self.config.root))
        max_iter = max_iterations or self.config.max_iterations
        hooks = tool_ctx.extra.get("hooks")
        if hooks is not None:
            await hooks.fire("on_run_start", prompt=str(user_input)[:500])

        try:
            resolved = self.providers.resolve(model_ref)
        except ProviderError as exc:
            # primary ref unusable (unknown model / no catalog entry) —
            # try the configured failover chain before giving up
            for alt in self._fallback_chain(model_ref):
                try:
                    resolved = self.providers.resolve(alt)
                    yield StatusEvent(f"{model_ref or 'default model'} "
                                      f"unavailable — using {alt}")
                    break
                except ProviderError:
                    continue
            else:
                if hooks is not None:
                    await hooks.fire("on_error", error=str(exc)[:500])
                yield ErrorEvent(str(exc))
                yield RunFinished(reason="error", session_id=session_id)
                return

        yield RunStarted(session_id=session_id, model=resolved.ref,
                         backbone=backbone, bot=bot)

        # ---- assemble context -----------------------------------------
        history: list[dict[str, Any]] = []
        if persist:
            history = self.db.history(session_id)

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            *history,
            {"role": "user", "content": user_input},
        ]
        if persist:
            self.db.add_message(session_id, "user", user_input)

        schemas = self.tools.schemas(allowed, denied)

        for iteration in range(max_iter):
            # compression check (system prompt excluded from estimate)
            if needs_compression(messages[1:], self.config.context_window,
                                 self.config.compression_threshold):
                yield StatusEvent("context near limit — compressing…")
                compressed = await compress(
                    messages[1:], self.llm, resolved,
                    context_window=self.config.context_window)
                messages = [messages[0], *compressed]

            # ---- model call (with provider failover) --------------------
            response = None
            candidates = self._fallback_chain(resolved.ref)
            tried: set[str] = {resolved.ref}
            yielded_any = False
            while True:
                try:
                    async for ev in self.llm.stream(
                        resolved, messages,
                        tools=schemas or None,
                        temperature=temperature,
                    ):
                        if isinstance(ev, ModelComplete):
                            response = ev.response
                        else:
                            yielded_any = True
                            yield ev
                    break
                except ProviderError as exc:
                    # only fail over before any output was shown — replaying
                    # a partial stream would duplicate text in the transcript
                    nxt = None
                    if not yielded_any:
                        while candidates:
                            cand = candidates.pop(0)
                            if cand in tried:
                                continue
                            try:
                                nxt = self.providers.resolve(cand)
                            except ProviderError:
                                continue
                            tried.add(cand)
                            break
                    if nxt is None:
                        if hooks is not None:
                            await hooks.fire("on_error", error=str(exc)[:500])
                        yield ErrorEvent(str(exc), retriable=True)
                        yield RunFinished(reason="error", session_id=session_id)
                        return
                    yield StatusEvent(f"{resolved.ref} failed — "
                                      f"falling back to {nxt.ref}")
                    resolved = nxt
                    response = None

            if response is None:
                if hooks is not None:
                    await hooks.fire("on_error", error="model returned no response")
                yield ErrorEvent("model returned no response")
                yield RunFinished(reason="error", session_id=session_id)
                return

            # persist assistant message
            assistant_msg: dict[str, Any] = {"role": "assistant",
                                             "content": response.text or ""}
            if response.tool_calls:
                assistant_msg["tool_calls"] = [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.name,
                                  "arguments": tc.raw_arguments or
                                  _dumps(tc.arguments)}}
                    for tc in response.tool_calls
                ]
            messages.append(assistant_msg)
            if persist:
                self.db.add_message(
                    session_id, "assistant", response.text or "",
                    tool_calls=[{"id": tc.id, "name": tc.name,
                                 "arguments": tc.arguments}
                                for tc in response.tool_calls] or None,
                    tokens_in=response.usage.input_tokens,
                    tokens_out=response.usage.output_tokens,
                )

            # ---- no tool calls → done ---------------------------------
            if not response.tool_calls:
                if hooks is not None:
                    await hooks.fire("on_run_end", reason="stop")
                yield RunFinished(reason="stop", session_id=session_id)
                return

            # ---- execute tool calls -----------------------------------
            for tc in response.tool_calls:
                yield ThinkingEvent(
                    text=f"Considering using tool `{tc.name}` with arguments: "
                         f"{tc.arguments}")
                if persist:
                    self.db.add_message(session_id, "thinking",
                                        f"Considering using tool `{tc.name}` "
                                        f"with arguments: {tc.arguments}")
                yield ToolCallStarted(id=tc.id, name=tc.name, arguments=tc.arguments)
                start = time.monotonic()
                result, is_error, denied_flag = await self.tools.dispatch(
                    tc.name, tc.arguments, tool_ctx)
                duration = int((time.monotonic() - start) * 1000)
                yield ToolCallFinished(
                    id=tc.id, name=tc.name, arguments=tc.arguments,
                    result=result, is_error=is_error, duration_ms=duration,
                    denied=denied_flag)
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "content": result})
                if persist:
                    self.db.add_message(session_id, "tool", result,
                                        tool_call_id=tc.id, name=tc.name)

            if iteration == max_iter - 1:
                break

        if hooks is not None:
            await hooks.fire("on_run_end", reason="max_iterations")
        yield RunFinished(reason="max_iterations", session_id=session_id)

    # ------------------------------------------------------------------
    async def run_silent(self, **kwargs) -> str:
        """Run a turn collecting only final text (used by cron/delegation)."""
        text_parts: list[str] = []
        async for ev in self.run(**kwargs):
            from .events import TextDelta
            if isinstance(ev, TextDelta):
                text_parts.append(ev.text)
            elif isinstance(ev, ErrorEvent):
                return f"[error] {ev.message}"
        return "".join(text_parts).strip()


def _dumps(obj: Any) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)
