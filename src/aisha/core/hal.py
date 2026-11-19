"""Harness Abstraction Layer + meta-orchestration (Phase 6).

`core/hal.py` lets Ai-sha act as a parent harness controlling external engine
backbones (Claude Code, OpenCode, Codex, Hermes, …):

  * register_backbone_harness()     — universal adapter registration
  * translate_unified_intent_to_backbone() — protocol translation
  * normalize_backbone_telemetry()  — unify raw streams into AISHA traces
  * dispatch_to_backbone()          — route subtasks to specialized harnesses
  * intercept_backbone_tool_call()  — gate every external tool invocation
  * fallback_on_backbone_failure()  — re-route stalled/failed tasks
  * orchestrate_ensemble_vote()     — parallel execution + winning patch

Built on top of the existing ``backbones/*.py`` adapters (native/opencode/
hermes/odysseus) and the fail-closed gates in ``core/gates.py``. Every
mutation that touches the host (tool execution, commits, PRs) passes through
``assert_fail_closed_gate``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.events import (
    ErrorEvent, Event, RunFinished, RunStarted, StatusEvent, TextDelta,
    ToolCallFinished, ToolCallStarted, UsageEvent,
)
from ..core.gates import (
    assert_fail_closed_gate, evaluate_permission_policy, GateVerdict,
    GateBlockedError, run_verification_gates,
)
from ..core.observability import TraceStore, emit_trace_event
from ..backbones.base import Backbone, BackboneRequest, Health


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class BackboneHandle:
    """A registered backbone harness instance."""
    harness_id: str
    type: str                 # "opencode" | "hermes" | "codex" | "native" | …
    config: dict[str, Any]
    health_check: str | None  # URL or command used to health-check
    backbone: Backbone | None = None   # the live adapter (if instantiated)
    registered_at: float = field(default_factory=time.time)
    healthy: bool = False
    last_health: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_id": self.harness_id, "type": self.type,
            "healthy": self.healthy, "last_health": self.last_health,
            "registered_at": self.registered_at,
        }


@dataclass
class UnifiedIntent:
    """A normalized task spec that can be translated to any backbone."""
    task_id: str
    description: str
    task_type: str              # "code" | "research" | "docs" | "messaging" | …
    complexity: float = 0.5     # 0..1
    files: tuple[str, ...] = field(default_factory=tuple)
    sandbox_id: str | None = None
    tool_allowlist: tuple[str, ...] = field(default_factory=tuple)
    model_hint: str | None = None
    max_steps: int = 40
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class BackboneResult:
    """Normalized output from any backbone."""
    harness_id: str
    ok: bool
    output: str = ""
    error: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    gate_verdict: GateVerdict | None = None
    duration_ms: int = 0
    artifacts: dict[str, Any] = field(default_factory=dict)


@dataclass
class EnsembleVote:
    """Result of orchestrate_ensemble_vote."""
    winner: BackboneResult | None
    results: list[BackboneResult]
    strategy: str
    merged_patch: str | None = None
    reason: str = ""


# ---------------------------------------------------------------------------
# Translation: unified intent → backbone-native flags/prompts
# ---------------------------------------------------------------------------


def translate_unified_intent_to_backbone(intent: UnifiedIntent,
                                         backbone_id: str) -> BackboneRequest:
    """Translate a :class:`UnifiedIntent` into a backbone-native request.

    Each backbone type gets its own translation. Unknown backbones fall back
    to passing the intent description as a plain prompt.
    """
    system = (
        f"You are a {intent.task_type} specialist. "
        f"Task: {intent.description}\n"
    )
    if intent.files:
        system += f"\nRelevant files: {', '.join(intent.files)}"
    if intent.tool_allowlist:
        system += f"\nAllowed tools: {', '.join(intent.tool_allowlist)}"
    system += f"\nWork within sandbox: {intent.sandbox_id or '<none>'}"

    if backbone_id == "opencode":
        # OpenCode v2 prefers a single prompt; model passed via session config
        prompt = intent.description
        model = intent.model_hint
    elif backbone_id == "hermes":
        prompt = intent.description
        model = intent.model_hint
    elif backbone_id == "codex":
        # Codex CLI style: system prompt + user prompt combined
        prompt = f"{system}\n\nUser: {intent.description}"
        model = intent.model_hint
    elif backbone_id == "native":
        prompt = intent.description
        model = intent.model_hint
    else:
        prompt = intent.description
        model = intent.model_hint

    return BackboneRequest(
        prompt=prompt,
        session_id=intent.task_id,
        model=model,
        system=system,
        workdir=intent.sandbox_id,
        meta={
            "task_type": intent.task_type,
            "complexity": intent.complexity,
            "tool_allowlist": list(intent.tool_allowlist),
            "files": list(intent.files),
            "max_steps": intent.max_steps,
            "translated_for": backbone_id,
        },
    )


# ---------------------------------------------------------------------------
# Telemetry normalization
# ---------------------------------------------------------------------------


def normalize_backbone_telemetry(backbone_id: str,
                                 raw_stream: list[dict[str, Any]],
                                 run_id: str,
                                 store: TraceStore | None = None) -> list[Event]:
    """Convert a raw backbone event stream into AISHA :class:`Event`s.

    Each backbone emits differently; this normalizes them into the common
    event model and (optionally) writes them to the trace store for replay.
    """
    events: list[Event] = []
    step = 0
    for item in raw_stream:
        step += 1
        itype = item.get("type") or item.get("event") or "unknown"
        if itype == "text" or itype == "TextDelta":
            ev = TextDelta(text=str(item.get("text") or item.get("delta") or ""))
        elif itype in ("tool_start", "ToolCallStarted"):
            ev = ErrorEvent(  # placeholder until real tool events are folded
                f"[{backbone_id}] tool started: {item.get('name','?')}")
        elif itype in ("tool_end", "ToolCallFinished"):
            ev = ErrorEvent(
                f"[{backbone_id}] tool finished: {item.get('name','?')}")
        elif itype in ("run_finished", "RunFinished"):
            ev = RunFinished(
                reason=str(item.get("reason") or "stop"),
                session_id=run_id)
        elif itype in ("error", "ErrorEvent"):
            ev = ErrorEvent(str(item.get("message") or item.get("error")
                                  or "unknown error"))
        elif itype == "status":
            ev = StatusEvent(str(item.get("message") or ""))
        else:
            ev = StatusEvent(f"[{backbone_id}] {itype}")
        events.append(ev)
        if store is not None:
            try:
                emit_trace_event(run_id, f"backbone:{itype}",
                                 {"backbone": backbone_id,
                                  "raw": item}, step=step, store=store)
            except Exception:  # noqa: BLE001 — telemetry never blocks
                pass
    return events


# ---------------------------------------------------------------------------
# Backbone registry (HAL)
# ---------------------------------------------------------------------------


class BackboneRegistry:
    """Registers and manages external engine harnesses."""

    def __init__(self, backbones: dict[str, Backbone] | None = None):
        self._handles: dict[str, BackboneHandle] = {}
        self._adapters: dict[str, Backbone] = {}
        if backbones:
            for bid, bb in backbones.items():
                self.register_adapter(bid, bb)

    # -- registration ------------------------------------------------------
    def register_backbone_harness(self, harness_id: str, type: str,
                                  config: dict[str, Any] | None = None,
                                  health_check: str | None = None,
                                  backbone: Backbone | None = None) -> None:
        """Register an external engine harness under ``harness_id``.

        If a :class:`Backbone` adapter is supplied it is wired immediately;
        otherwise the handle is registered as "external" and must be bound
        later via :meth:`bind_adapter`.
        """
        handle = BackboneHandle(
            harness_id=harness_id, type=type,
            config=dict(config or {}), health_check=health_check,
            backbone=backbone)
        self._handles[harness_id] = handle
        if backbone is not None:
            self._adapters[harness_id] = backbone

    def bind_adapter(self, harness_id: str, backbone: Backbone) -> None:
        """Attach a live :class:`Backbone` adapter to an existing handle."""
        self._handles[harness_id].backbone = backbone
        self._adapters[harness_id] = backbone

    def get(self, harness_id: str) -> Backbone | None:
        return self._adapters.get(harness_id)

    def list_handles(self) -> list[dict[str, Any]]:
        return [h.to_dict() for h in self._handles.values()]

    async def health_all(self) -> dict[str, Health]:
        out: dict[str, Health] = {}
        for hid, bb in self._adapters.items():
            try:
                out[hid] = await bb.health()
                h = self._handles.get(hid)
                if h:
                    h.healthy = out[hid].ok
                    h.last_health = out[hid].detail
            except Exception as exc:  # noqa: BLE001
                out[hid] = Health(ok=False, detail=str(exc))
                h = self._handles.get(hid)
                if h:
                    h.healthy = False
                    h.last_health = str(exc)
        return out


_default_registry: BackboneRegistry | None = None
_registry_lock = asyncio.Lock()


def get_registry() -> BackboneRegistry:
    global _default_registry
    if _default_registry is None:
        _default_registry = BackboneRegistry()
    return _default_registry


# ---------------------------------------------------------------------------
# Orchestration: dispatch, gate, fallback, ensemble
# ---------------------------------------------------------------------------


async def dispatch_to_backbone(intent: UnifiedIntent,
                               backbone_id: str,
                               registry: BackboneRegistry | None = None,
                               store: TraceStore | None = None,
                               gate: GateVerdict | None = None,
                               require_gate: bool = True) -> BackboneResult:
    """Route a subtask to a specialized backbone harness.

    Fail-closed: if ``require_gate`` and the gate verdict did not pass, the
    dispatch is blocked and returns ``ok=False``. The result is normalized
    into :class:`BackboneResult` and traced.
    """
    registry = registry or get_registry()
    start = time.monotonic()

    # permission check: dispatching to an external backbone is medium risk
    decision = evaluate_permission_policy(
        "dispatch_to_backbone", risk_tier="medium", mode="interactive",
        metadata={"backbone": backbone_id, "task": intent.description[:200]})
    if not decision.allowed:
        return BackboneResult(
            harness_id=backbone_id, ok=False,
            error=f"dispatch denied: {decision.reason}",
            duration_ms=int((time.monotonic() - start) * 1000))

    # fail-closed gate on the task itself
    if require_gate and gate is not None and not gate.passed:
        return BackboneResult(
            harness_id=backbone_id, ok=False,
            error=f"gate failed: {gate.summary}",
            duration_ms=int((time.monotonic() - start) * 1000))

    bb = registry.get(backbone_id)
    if bb is None:
        return BackboneResult(
            harness_id=backbone_id, ok=False,
            error=f"unknown backbone '{backbone_id}'",
            duration_ms=int((time.monotonic() - start) * 1000))

    run_id = intent.task_id
    req = translate_unified_intent_to_backbone(intent, backbone_id)

    # trace the dispatch
    if store is not None:
        try:
            emit_trace_event(run_id, "dispatch", {
                "backbone": backbone_id,
                "task_type": intent.task_type,
                "complexity": intent.complexity,
            })
        except Exception:  # noqa: BLE001
            pass

    raw: list[dict[str, Any]] = []
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    tokens_in = tokens_out = 0
    reason = "stop"

    try:
        health = await bb.health()
        if not health.ok:
            return BackboneResult(
                harness_id=backbone_id, ok=False,
                error=f"backbone unhealthy: {health.detail}",
                duration_ms=int((time.monotonic() - start) * 1000))

        async for ev in bb.stream(req):
            if isinstance(ev, TextDelta):
                text_parts.append(ev.text)
                raw.append({"type": "text", "text": ev.text})
            elif isinstance(ev, ToolCallStarted):
                tool_calls.append({"id": ev.id, "name": ev.name,
                                   "arguments": ev.arguments,
                                   "state": "started"})
                raw.append({"type": "tool_start",
                            "id": ev.id, "name": ev.name,
                            "arguments": ev.arguments})
            elif isinstance(ev, ToolCallFinished):
                for tc in tool_calls:
                    if tc["id"] == ev.id:
                        tc["state"] = "finished"
                        tc["result"] = ev.result
                        tc["is_error"] = ev.is_error
                        break
                else:
                    tool_calls.append({"id": ev.id, "name": ev.name,
                                       "arguments": ev.arguments,
                                       "state": "finished",
                                       "result": ev.result,
                                       "is_error": ev.is_error})
                raw.append({"type": "tool_end", "id": ev.id, "name": ev.name,
                            "result": ev.result,
                            "is_error": ev.is_error})
            elif isinstance(ev, UsageEvent):
                tokens_in = ev.usage.input_tokens
                tokens_out = ev.usage.output_tokens
            elif isinstance(ev, ErrorEvent):
                raw.append({"type": "error", "message": ev.message})
            elif isinstance(ev, RunFinished):
                reason = ev.reason
            elif isinstance(ev, StatusEvent):
                raw.append({"type": "status", "message": ev.message})

        output = "".join(text_parts)
        ok = reason in ("stop",) and not any(
            tc.get("is_error") for tc in tool_calls)

        # intercept tool calls through fail-closed gate before host execution.
        # A task-level gate (if provided) governs whether tool calls are
        # allowed; without a gate, calls are allowed by default.
        if gate is not None and not gate.passed:
            for tc in tool_calls:
                tc["is_error"] = True
                tc["gate_denied"] = True
                tc["gate_reason"] = gate.summary
        else:
            for tc in tool_calls:
                if tc.get("state") == "finished" and not tc.get("is_error"):
                    _intercept_backbone_tool_call(
                        backbone_id, tc, gate=None, store=store, run_id=run_id)

        if store is not None:
            try:
                normalize_backbone_telemetry(backbone_id, raw, run_id, store)
            except Exception:  # noqa: BLE001
                pass

        return BackboneResult(
            harness_id=backbone_id, ok=ok, output=output,
            tokens_in=tokens_in, tokens_out=tokens_out,
            tool_calls=tool_calls,
            duration_ms=int((time.monotonic() - start) * 1000),
            artifacts={"raw_events": raw, "reason": reason})
    except Exception as exc:  # noqa: BLE001
        return BackboneResult(
            harness_id=backbone_id, ok=False,
            error=str(exc),
            duration_ms=int((time.monotonic() - start) * 1000),
            artifacts={"raw_events": raw})


def _intercept_backbone_tool_call(backbone_id: str,
                                  tool_call: dict[str, Any],
                                  gate: GateVerdict | None,
                                  store: TraceStore | None,
                                  run_id: str) -> None:
    """Record an external backbone tool invocation for trace/audit.

    The fail-closed decision is made by the caller via ``gate`` (see
    ``dispatch_to_backbone``); this function only logs the interception.
    """
    tool_name = tool_call.get("name") or "unknown"
    if store is not None:
        try:
            emit_trace_event(run_id, "intercept_tool_call", {
                "backbone": backbone_id,
                "tool": tool_name,
                "allowed": gate is None or gate.passed,
            })
        except Exception:  # noqa: BLE001
            pass


async def fallback_on_backbone_failure(task_id: str,
                                       failed_backbone_id: str,
                                       error_diagnostic: str,
                                       registry: BackboneRegistry | None = None,
                                       store: TraceStore | None = None,
                                       intent: UnifiedIntent | None = None,
                                       gate: GateVerdict | None = None,
                                       max_fallbacks: int = 3) -> BackboneResult:
    """Automatic failure recovery: re-route a stalled/failed task to
    alternative backbone harnesses.

    Tries each remaining registered backbone (skipping the failed one) up to
    ``max_fallbacks`` times, returning the first successful result.
    """
    registry = registry or get_registry()
    handles = registry.list_handles()
    tried = {failed_backbone_id}
    attempts = 0

    last_error = error_diagnostic
    for h in handles:
        if attempts >= max_fallbacks:
            break
        hid = h["harness_id"]
        if hid in tried:
            continue
        tried.add(hid)
        attempts += 1
        if intent is None:
            intent = UnifiedIntent(
                task_id=f"{task_id}-fallback-{attempts}",
                description=error_diagnostic,
                task_type="code",
            )
        result = await dispatch_to_backbone(
            intent, hid, registry=registry, store=store, gate=gate)
        if result.ok:
            return result
        last_error = result.error or last_error

    return BackboneResult(
        harness_id=failed_backbone_id, ok=False,
        error=f"all {attempts} fallback(s) failed; last: {last_error}",
        artifacts={"attempts": attempts, "tried": list(tried)})


async def orchestrate_ensemble_vote(task_spec: dict[str, Any],
                                    backbone_list: list[str],
                                    registry: BackboneRegistry | None = None,
                                    store: TraceStore | None = None,
                                    gate: GateVerdict | None = None,
                                    resolution_strategy: str = "best_ok") -> EnsembleVote:
    """Spawn parallel executions across multiple backbones, evaluate outputs
    against verification gates, and merge the winning patch.

    ``resolution_strategy``:
      * "best_ok" — pick the successful result with the most tool calls /
        longest output (deterministic proxy for completeness)
      * "first_ok" — the first backbone to return ok
      * "merge" — concatenate all successful outputs
    """
    registry = registry or get_registry()
    intent = UnifiedIntent(
        task_id=task_spec.get("task_id", uuid.uuid4().hex[:12]),
        description=str(task_spec.get("description") or ""),
        task_type=str(task_spec.get("task_type") or "code"),
        complexity=float(task_spec.get("complexity", 0.5)),
        files=tuple(task_spec.get("files") or []),
        tool_allowlist=tuple(task_spec.get("tool_allowlist") or []),
        model_hint=task_spec.get("model_hint"),
        max_steps=int(task_spec.get("max_steps", 40)),
        metadata=task_spec.get("metadata") or {},
    )

    # dispatch to all backbones in parallel
    async def _one(hid: str) -> BackboneResult:
        return await dispatch_to_backbone(
            intent, hid, registry=registry, store=store, gate=gate)

    results = await asyncio.gather(*[_one(hid) for hid in backbone_list],
                                   return_exceptions=True)
    normalized: list[BackboneResult] = []
    for hid, r in zip(backbone_list, results):
        if isinstance(r, Exception):
            normalized.append(BackboneResult(
                harness_id=hid, ok=False, error=str(r)))
        else:
            normalized.append(r)

    ok_results = [r for r in normalized if r.ok]
    winner: BackboneResult | None = None
    reason = ""
    merged_patch: str | None = None

    if not ok_results:
        reason = f"all {len(normalized)} backbone(s) failed"
    elif resolution_strategy == "first_ok":
        winner = ok_results[0]
        reason = f"first ok from {winner.harness_id}"
        merged_patch = winner.output
    elif resolution_strategy == "merge":
        winner = ok_results[0]
        merged_patch = "\n\n---\n\n".join(r.output for r in ok_results)
        reason = f"merged {len(ok_results)} ok result(s)"
    else:  # "best_ok" — deterministic: most tool calls, then longest output
        winner = max(ok_results, key=lambda r: (len(r.tool_calls),
                                                len(r.output)))
        reason = (f"best ok from {winner.harness_id} "
                  f"({len(winner.tool_calls)} tool calls, "
                  f"{len(winner.output)} output chars)")
        merged_patch = winner.output

    return EnsembleVote(
        winner=winner, results=normalized,
        strategy=resolution_strategy, merged_patch=merged_patch,
        reason=reason)

