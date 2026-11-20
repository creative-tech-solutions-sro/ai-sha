"""Tool registry — self-registering tools (Hermes pattern).

Tools register at import time via the @tool decorator; the loop asks the
registry for schemas (filtered by allow/deny patterns) and dispatches calls.
"""

from __future__ import annotations

import fnmatch
import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import AishaConfig
from ..core.events import Event

# Approval levels: "never" (safe, always runs) | "dangerous" (prompts under
# default policy) | "always" (always prompts)
ApprovalCB = Callable[[str, dict[str, Any]], Awaitable[bool]]
EmitCB = Callable[[Event], Awaitable[None]]


@dataclass
class ToolContext:
    """Everything a tool handler may touch."""
    config: AishaConfig
    cwd: Path
    bot: str = ""
    interactive: bool = True
    approve: ApprovalCB | None = None
    emit: EmitCB | None = None
    # optional subsystems (wired by the CLI/manager)
    db: Any = None            # aisha.storage.db.Database
    manager: Any = None       # aisha.bots.manager.BotManager
    cron: Any = None          # aisha.cron.scheduler.Scheduler
    skills: Any = None        # aisha.skills.loader.SkillRegistry
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    approval: str = "never"
    source: str = "builtin"

    @property
    def dangerous(self) -> bool:
        return self.approval in ("dangerous", "always")

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters or {"type": "object", "properties": {}},
        }

    def is_async(self) -> bool:
        return inspect.iscoroutinefunction(self.handler)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    # -- registration ----------------------------------------------------
    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def tool(self, name: str, description: str, parameters: dict[str, Any],
             approval: str = "never", source: str = "builtin"):
        def deco(fn):
            self.register(ToolSpec(name=name, description=description,
                                   parameters=parameters, handler=fn,
                                   approval=approval, source=source))
            return fn
        return deco

    # -- lookup ----------------------------------------------------------
    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def all(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def schemas(self, allowed: list[str] | None = None,
                denied: list[str] | None = None) -> list[dict[str, Any]]:
        return [t.schema() for t in self._tools.values()
                if _allowed(t.name, allowed) and not _denied(t.name, denied)]

    def names(self, allowed: list[str] | None = None,
              denied: list[str] | None = None) -> list[str]:
        return [t.name for t in self._tools.values()
                if _allowed(t.name, allowed) and not _denied(t.name, denied)]

    # -- dispatch --------------------------------------------------------
    async def dispatch(self, name: str, arguments: dict[str, Any],
                       ctx: ToolContext) -> tuple[str, bool, bool]:
        """Execute a tool. Returns (result_text, is_error, denied)."""
        spec = self._tools.get(name)
        if spec is None:
            return (f"Unknown tool: {name}. Available: "
                    f"{', '.join(sorted(self._tools))}"), True, False

        # approval gate
        if spec.approval != "never" and _needs_approval(spec, ctx):
            allowed = bool(ctx.approve) and await ctx.approve(name, arguments or {})
            if not allowed:
                return f"User denied approval for tool '{name}'.", False, True

        hooks = ctx.extra.get("hooks")
        if hooks is not None:
            await hooks.fire("pre_tool", tool=name,
                             args=str(arguments or {})[:300])

        try:
            kwargs = _bind_arguments(spec, arguments or {})
            if spec.is_async():
                result = await spec.handler(ctx, **kwargs)
            else:
                result = spec.handler(ctx, **kwargs)
            text = result if isinstance(result, str) else json.dumps(
                result, ensure_ascii=False, default=str)
            out = (_truncate(text), False, False)
        except TypeError as exc:
            out = (f"Invalid arguments for '{name}': {exc}", True, False)
        except Exception as exc:  # noqa: BLE001 — tools must not kill the loop
            out = (f"Tool '{name}' failed: {type(exc).__name__}: {exc}",
                   True, False)

        if hooks is not None:
            await hooks.fire(
                "post_tool", tool=name,
                status="error" if out[1] else "ok",
                result=out[0][:200])
        return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_RESULT_LIMIT = 30_000


def _truncate(text: str, limit: int = _RESULT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated {len(text) - limit} chars]"


def _needs_approval(spec: ToolSpec, ctx: ToolContext) -> bool:
    mode = ctx.config.approval.mode
    if mode == "never":
        return False
    if mode == "always":
        return spec.approval != "never"
    # "dangerous" (default)
    return spec.dangerous


def _allowed(name: str, patterns: list[str] | None) -> bool:
    if not patterns:
        return True
    return any(fnmatch.fnmatch(name, p) for p in patterns)


def _denied(name: str, patterns: list[str] | None) -> bool:
    if not patterns:
        return False
    return any(fnmatch.fnmatch(name, p) for p in patterns)


def _bind_arguments(spec: ToolSpec, arguments: dict[str, Any]) -> dict[str, Any]:
    """Drop unexpected keys (models sometimes hallucinate params)."""
    try:
        sig = inspect.signature(spec.handler)
    except (TypeError, ValueError):
        return arguments
    params = list(sig.parameters.values())[1:]  # skip ctx
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return arguments
    valid = {p.name for p in params}
    return {k: v for k, v in arguments.items() if k in valid}


# ---------------------------------------------------------------------------
# global registry + discovery
# ---------------------------------------------------------------------------

REGISTRY = ToolRegistry()
_modules_loaded = False


def load_builtin_tools() -> ToolRegistry:
    """Import all builtin tool modules (self-registration at import time)."""
    global _modules_loaded
    if not _modules_loaded:
        from . import (  # noqa: F401 — import side effect = registration
            shell, files, search, web, skill_tool, bots, cron_tool,
            mcp_tool, app_gen,
        )
        _modules_loaded = True
    return REGISTRY
