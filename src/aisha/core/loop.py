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
        tool_ctx = tool_ctx or ToolContext(config=self.config, cwd=self.config.root)
        max_iter = max_iterations or self.config.max_iterations

        try:
            resolved = self.providers.resolve(model_ref)
        except ProviderError as exc:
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

            # ---- model call -------------------------------------------
            response = None
            try:
                async for ev in self.llm.stream(
                    resolved, messages,
                    tools=schemas or None,
                    temperature=temperature,
                ):
                    if isinstance(ev, ModelComplete):
                        response = ev.response
                    else:
                        yield ev
            except ProviderError as exc:
                yield ErrorEvent(str(exc), retriable=True)
                yield RunFinished(reason="error", session_id=session_id)
                return

            if response is None:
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
                yield RunFinished(reason="stop", session_id=session_id)
                return

            # ---- execute tool calls -----------------------------------
            for tc in response.tool_calls:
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
