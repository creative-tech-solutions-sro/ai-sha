"""Backbone protocol — every backbone yields AISHA events uniformly."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..core.events import Event


@dataclass
class Health:
    ok: bool
    detail: str = ""
    version: str = ""
    url: str = ""
    # optional extra info (e.g. remote admin login state for hermes)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class BackboneRequest:
    prompt: str
    session_id: str = ""          # AISHA session (for logging/persistence)
    model: str | None = None      # optional model hint
    system: str | None = None
    workdir: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Backbone(Protocol):
    id: str
    label: str

    async def health(self) -> Health: ...

    async def stream(self, req: BackboneRequest) -> AsyncIterator[Event]:
        """Run one prompt; yields events, ends with RunFinished."""
        ...

    async def aclose(self) -> None: ...
