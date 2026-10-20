"""Backbone router — task classification + health-aware fallback.

Config (aisha.toml [router]): task-type → backbone id, e.g.
    [router]
    code = "opencode"
    research = "odysseus"
    messaging = "hermes"
    default = "native"
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

from ..config import AishaConfig
from ..core.events import Event, StatusEvent
from .base import Backbone, BackboneRequest

_TASK_KEYWORDS: dict[str, tuple[str, ...]] = {
    "code": ("code", "function", "bug", "fix", "refactor", "test", "compile",
             "python", "typescript", "javascript", "repo", "file", "git",
             "error", "stacktrace", "implement", "class", "variable"),
    "research": ("research", "search", "find out", "compare", "sources",
                 "deep dive", "investigate", "latest", "news"),
    "docs": ("document", "write up", "notes", "email", "calendar", "draft",
             "report", "summary of the doc"),
    "messaging": ("message", "notify", "announce", "tell the team", "broadcast"),
}

_TYPE_ORDER = ("code", "research", "docs", "messaging")


def classify(text: str) -> str:
    low = text.lower()
    scores: dict[str, int] = {}
    for task, words in _TASK_KEYWORDS.items():
        # word-boundary matching so "fastest" doesn't count as "test"
        scores[task] = sum(1 for w in words
                           if re.search(rf"\b{re.escape(w)}\b", low))
    best = max(_TYPE_ORDER, key=lambda t: scores.get(t, 0))
    return best if scores.get(best, 0) > 0 else "default"


def _is_enabled(config: AishaConfig, name: str) -> bool:
    """[backbones.<id>] enabled = false drops it from routing (native: always)."""
    if name == "native":
        return True
    bcfg = (config.backbones or {}).get(name)
    if bcfg is None:
        return True
    return bool(getattr(bcfg, "enabled", True))


class BackboneRouter:
    def __init__(self, config: AishaConfig, backbones: dict[str, Backbone]):
        self.config = config
        # drop backbones disabled in aisha.toml (native is always available)
        self.backbones = {k: v for k, v in backbones.items()
                          if _is_enabled(config, k)}
        self.router_cfg = {**(config.router or {})}

    # ------------------------------------------------------------------
    def candidates(self, prompt: str, hint: str | None = None) -> list[str]:
        if hint and hint in self.backbones:
            # explicit backbone id (CLI --backbone) — try it first
            order = [hint, "native"]
        else:
            task = hint or classify(prompt)
            preferred = self.router_cfg.get(task) or self.router_cfg.get("default") \
                or "native"
            order = [preferred, "native"]
        # then any other enabled backbone
        order += [b for b in self.backbones if b not in order]
        out: list[str] = []
        for b in order:
            if b in self.backbones and b not in out:
                out.append(b)
        if "native" not in out and "native" in self.backbones:
            out.append("native")
        return out

    async def stream(self, req: BackboneRequest,
                     hint: str | None = None) -> AsyncIterator[Event]:
        """Pick a backbone by task type; fall back on health/runtime failure."""
        names = self.candidates(req.prompt, hint)
        last_error: str = ""
        for i, name in enumerate(names):
            bb = self.backbones[name]
            health = await bb.health()
            if not health.ok:
                last_error = f"{name}: {health.detail}"
                if i == len(names) - 1:
                    yield StatusEvent(f"backbone {name} unavailable "
                                      f"({health.detail})")
                continue
            if name != (hint or names[0]):
                yield StatusEvent(f"routing → backbone '{name}'"
                                  + (f" ({health.version})" if health.version else ""))
            failed = False
            async for ev in bb.stream(req):
                from ..core.events import ErrorEvent, RunFinished
                if isinstance(ev, ErrorEvent):
                    failed = True
                    last_error = ev.message
                yield ev
            if not failed:
                return
            if i < len(names) - 1:
                yield StatusEvent(f"backbone '{name}' failed "
                                  f"({last_error[:140]}) — falling back")
                continue
        # nothing worked
        from ..core.events import ErrorEvent, RunFinished
        if not last_error:
            last_error = "no backbones available"
        yield ErrorEvent(f"all backbones failed: {last_error}")
        yield RunFinished(reason="error", session_id=req.session_id)

    # ------------------------------------------------------------------
    async def aclose_all(self) -> None:
        for bb in self.backbones.values():
            try:
                await bb.aclose()
            except Exception:  # noqa: BLE001
                pass

    def summary(self) -> list[dict[str, Any]]:
        return [{"id": b.id, "label": b.label} for b in self.backbones.values()]
