"""Native backbone — AISHA's own agent loop as an executor."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from .. import __version__
from ..core.events import Event, RunFinished, ErrorEvent
from ..core.loop import AgentLoop
from ..core.prompt import DEFAULT_IDENTITY
from .base import BackboneRequest, Health


class NativeBackbone:
    id = "native"
    label = "AISHA native loop"

    def __init__(self, loop: AgentLoop, config, default_tool_ctx: Any = None):
        self.loop = loop
        self.config = config
        self.default_tool_ctx = default_tool_ctx

    async def health(self) -> Health:
        return Health(ok=True, version=__version__)

    async def stream(self, req: BackboneRequest) -> AsyncIterator[Event]:
        tool_ctx = req.meta.get("tool_ctx") or self.default_tool_ctx
        session_id = req.session_id or self.loop.db.create_session(
            bot=str(req.meta.get("bot", "")), channel="backbone:native")
        try:
            async for ev in self.loop.run(
                session_id=session_id,
                user_input=req.prompt,
                system=req.system or DEFAULT_IDENTITY,
                model_ref=req.model,
                tool_ctx=tool_ctx,
                backbone="native",
                bot=str(req.meta.get("bot", "")),
                persist=bool(req.meta.get("persist", True)),
            ):
                yield ev
        except Exception as exc:  # noqa: BLE001
            yield ErrorEvent(f"native backbone: {type(exc).__name__}: {exc}")
            yield RunFinished(reason="error", session_id=session_id)

    async def aclose(self) -> None:
        return None
