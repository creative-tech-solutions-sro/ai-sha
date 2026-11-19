"""Tests for Phase 6 core/hal.py — harness abstraction layer & orchestration."""

from __future__ import annotations

from pathlib import Path
import asyncio

import pytest

from aisha.core.hal import (
    BackboneRegistry, BackboneHandle, UnifiedIntent, BackboneResult,
    EnsembleVote, translate_unified_intent_to_backbone,
    normalize_backbone_telemetry, dispatch_to_backbone,
    fallback_on_backbone_failure, orchestrate_ensemble_vote,
    get_registry,
)
from aisha.core.gates import GateVerdict
from aisha.core.observability import TraceStore


# ---------------------------------------------------------------------------
# Fake backbone for testing
# ---------------------------------------------------------------------------


class FakeBackbone:
    id = "fake"
    label = "Fake backbone"

    def __init__(self, healthy: bool = True, fail_stream: bool = False,
                 output: str = "fake result", tool_calls: int = 0):
        self.healthy_flag = healthy
        self.fail_stream = fail_stream
        self.output = output
        self.tool_calls = tool_calls
        self.calls = 0

    async def health(self):
        from aisha.backbones.base import Health
        return Health(ok=self.healthy_flag, detail="ok" if self.healthy_flag
                      else "down")

    async def stream(self, req):
        from aisha.core.events import (
            TextDelta, RunFinished, ErrorEvent, ToolCallStarted,
            ToolCallFinished, UsageEvent, Usage,
        )
        self.calls += 1
        if self.fail_stream:
            yield ErrorEvent("boom")
            yield RunFinished(reason="error", session_id=req.session_id)
            return
        for i in range(self.tool_calls):
            tid = f"tc{i}"
            yield ToolCallStarted(id=tid, name=f"tool{i}", arguments={})
            yield ToolCallFinished(id=tid, name=f"tool{i}", arguments={},
                                   result=f"result {i}", is_error=False)
        yield TextDelta(self.output)
        if self.tool_calls:
            yield UsageEvent(Usage(input_tokens=10, output_tokens=20))
        yield RunFinished(reason="stop", session_id=req.session_id)

    async def aclose(self):
        pass


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_register_and_list() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("h1", "opencode", {"port": 4097})
    handles = reg.list_handles()
    assert len(handles) == 1
    assert handles[0]["harness_id"] == "h1"
    assert handles[0]["type"] == "opencode"
    assert reg.get("h1") is None  # no adapter bound yet


def test_bind_adapter() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("h1", "native")
    bb = FakeBackbone()
    reg.bind_adapter("h1", bb)
    assert reg.get("h1") is bb


async def test_health_all() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("h1", "native")
    reg.bind_adapter("h1", FakeBackbone(healthy=True))
    reg.register_backbone_harness("h2", "hermes")
    reg.bind_adapter("h2", FakeBackbone(healthy=False))
    health = await reg.health_all()
    assert health["h1"].ok is True
    assert health["h2"].ok is False


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------


def test_translate_opencode() -> None:
    intent = UnifiedIntent(
        task_id="t1", description="refactor main.py", task_type="code",
        files=("main.py",), tool_allowlist=("read_file", "edit_file"))
    req = translate_unified_intent_to_backbone(intent, "opencode")
    assert req.session_id == "t1"
    assert req.prompt == "refactor main.py"
    assert req.meta["translated_for"] == "opencode"


def test_translate_codex_system_prompt() -> None:
    intent = UnifiedIntent(
        task_id="t2", description="write docs", task_type="docs")
    req = translate_unified_intent_to_backbone(intent, "codex")
    assert "write docs" in req.prompt
    assert "docs specialist" in req.system


# ---------------------------------------------------------------------------
# Telemetry normalization
# ---------------------------------------------------------------------------


def test_normalize_telemetry(tmp_path: Path) -> None:
    from aisha.core.events import TextDelta
    store = TraceStore(tmp_path / "trace.db")
    raw = [
        {"type": "text", "text": "hello"},
        {"type": "tool_start", "name": "read_file"},
        {"type": "run_finished", "reason": "stop"},
    ]
    events = normalize_backbone_telemetry("fake", raw, "run-1", store=store)
    assert len(events) == 3
    assert isinstance(events[0], TextDelta)
    assert events[0].text == "hello"
    trace = store.get_run_trace("run-1")
    assert len(trace) == 3
    store.close()


# ---------------------------------------------------------------------------
# dispatch_to_backbone
# ---------------------------------------------------------------------------


async def test_dispatch_ok() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("fake", "native")
    reg.bind_adapter("fake", FakeBackbone(output="hello world", tool_calls=2))
    intent = UnifiedIntent(task_id="t1", description="do it", task_type="code")
    result = await dispatch_to_backbone(intent, "fake", registry=reg)
    assert result.ok is True
    assert result.output == "hello world"
    assert len(result.tool_calls) == 2
    assert result.tokens_in == 10
    assert result.tokens_out == 20


async def test_dispatch_blocked_by_gate() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("fake", "native")
    reg.bind_adapter("fake", FakeBackbone(output="x"))
    intent = UnifiedIntent(task_id="t1", description="do it", task_type="code")
    gate = GateVerdict(passed=False, gates=[], summary="FAIL-CLOSED: bad")
    result = await dispatch_to_backbone(intent, "fake", registry=reg, gate=gate)
    assert result.ok is False
    assert "gate failed" in result.error


async def test_dispatch_unknown_backbone() -> None:
    reg = BackboneRegistry()
    intent = UnifiedIntent(task_id="t1", description="do it", task_type="code")
    result = await dispatch_to_backbone(intent, "nope", registry=reg)
    assert result.ok is False
    assert "unknown backbone" in result.error


async def test_dispatch_backbone_unhealthy() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("fake", "native")
    reg.bind_adapter("fake", FakeBackbone(healthy=False))
    intent = UnifiedIntent(task_id="t1", description="do it", task_type="code")
    result = await dispatch_to_backbone(intent, "fake", registry=reg)
    assert result.ok is False
    assert "unhealthy" in result.error


async def test_dispatch_stream_failure() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("fake", "native")
    reg.bind_adapter("fake", FakeBackbone(fail_stream=True))
    intent = UnifiedIntent(task_id="t1", description="do it", task_type="code")
    result = await dispatch_to_backbone(intent, "fake", registry=reg)
    assert result.ok is False


# ---------------------------------------------------------------------------
# fallback_on_backbone_failure
# ---------------------------------------------------------------------------


async def test_fallback_succeeds_on_second() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("bad", "native")
    reg.bind_adapter("bad", FakeBackbone(fail_stream=True))
    reg.register_backbone_harness("good", "native")
    reg.bind_adapter("good", FakeBackbone(output="recovered"))
    intent = UnifiedIntent(task_id="t1", description="do it", task_type="code")
    result = await fallback_on_backbone_failure(
        "t1", "bad", "boom", registry=reg, intent=intent)
    assert result.ok is True
    assert result.output == "recovered"


async def test_fallback_all_fail() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("bad1", "native")
    reg.bind_adapter("bad1", FakeBackbone(fail_stream=True))
    reg.register_backbone_harness("bad2", "native")
    reg.bind_adapter("bad2", FakeBackbone(fail_stream=True))
    intent = UnifiedIntent(task_id="t1", description="do it", task_type="code")
    result = await fallback_on_backbone_failure(
        "t1", "bad1", "boom", registry=reg, intent=intent, max_fallbacks=2)
    assert result.ok is False
    assert "all 1 fallback(s) failed" in result.error


# ---------------------------------------------------------------------------
# orchestrate_ensemble_vote
# ---------------------------------------------------------------------------


async def test_ensemble_first_ok() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("a", "native")
    reg.bind_adapter("a", FakeBackbone(fail_stream=True))
    reg.register_backbone_harness("b", "native")
    reg.bind_adapter("b", FakeBackbone(output="winner", tool_calls=1))
    reg.register_backbone_harness("c", "native")
    reg.bind_adapter("c", FakeBackbone(output="also ok", tool_calls=3))
    task = {"task_id": "e1", "description": "do it", "task_type": "code"}
    vote = await orchestrate_ensemble_vote(
        task, ["a", "b", "c"], registry=reg,
        resolution_strategy="first_ok")
    assert vote.winner is not None
    assert vote.winner.output == "winner"
    assert vote.strategy == "first_ok"


async def test_ensemble_best_ok() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("a", "native")
    reg.bind_adapter("a", FakeBackbone(output="short", tool_calls=1))
    reg.register_backbone_harness("b", "native")
    reg.bind_adapter("b", FakeBackbone(output="a much longer result",
                                         tool_calls=3))
    task = {"task_id": "e2", "description": "do it", "task_type": "code"}
    vote = await orchestrate_ensemble_vote(
        task, ["a", "b"], registry=reg,
        resolution_strategy="best_ok")
    assert vote.winner is not None
    assert vote.winner.output == "a much longer result"
    assert len(vote.winner.tool_calls) == 3


async def test_ensemble_merge() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("a", "native")
    reg.bind_adapter("a", FakeBackbone(output="part a"))
    reg.register_backbone_harness("b", "native")
    reg.bind_adapter("b", FakeBackbone(output="part b"))
    task = {"task_id": "e3", "description": "do it", "task_type": "code"}
    vote = await orchestrate_ensemble_vote(
        task, ["a", "b"], registry=reg,
        resolution_strategy="merge")
    assert vote.winner is not None
    assert "part a" in vote.merged_patch
    assert "part b" in vote.merged_patch


async def test_ensemble_all_fail() -> None:
    reg = BackboneRegistry()
    reg.register_backbone_harness("a", "native")
    reg.bind_adapter("a", FakeBackbone(fail_stream=True))
    task = {"task_id": "e4", "description": "do it", "task_type": "code"}
    vote = await orchestrate_ensemble_vote(
        task, ["a"], registry=reg)
    assert vote.winner is None
    assert "all 1 backbone(s) failed" in vote.reason


# ---------------------------------------------------------------------------
# get_registry singleton
# ---------------------------------------------------------------------------


def test_get_registry_singleton() -> None:
    r1 = get_registry()
    r2 = get_registry()
    assert r1 is r2
