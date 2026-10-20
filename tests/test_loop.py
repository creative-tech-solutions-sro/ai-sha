"""Agent loop with a mock LLM client: streaming, tool dispatch, iteration cap."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from aisha.core.events import (
    ModelComplete,
    ModelResponse,
    RunFinished,
    TextDelta,
    ToolCall,
    Usage,
)
from aisha.core.loop import AgentLoop
from aisha.providers.registry import (
    ModelInfo,
    ProviderError,
    ProviderInfo,
    ResolvedModel,
)
from aisha.storage.db import Database
from aisha.tools.registry import ToolContext, ToolRegistry


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeProviders:
    """Resolves any ref to a fixed ResolvedModel; no real keys needed."""

    def __init__(self):
        provider = ProviderInfo(
            id="fake", name="Fake", base_url="http://x", api="openai",
            free_tier=True, local=True,
            models=[ModelInfo(id="fake-model", name="Fake", free=True)],
        )
        self._resolved = ResolvedModel(provider=provider,
                                       model=provider.models[0], api_key=None)

    def resolve(self, ref=None):
        return self._resolved


class ScriptedLLM:
    """Yields a scripted list of ModelResponse objects, one per call."""

    def __init__(self, script: list[ModelResponse]):
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def stream(self, resolved, messages, tools=None, temperature=None):
        self.calls.append({"messages": messages, "tools": tools})
        resp = self.script.pop(0) if self.script else ModelResponse(text="done")
        # emit a text delta then the terminal ModelComplete
        if resp.text:
            yield TextDelta(resp.text)
        yield ModelComplete(resp)


def make_tools() -> ToolRegistry:
    reg = ToolRegistry()

    @reg.tool("echo", "Echo the input back.",
              {"type": "object", "properties": {"text": {"type": "string"}},
               "required": ["text"]}, approval="never")
    def echo(ctx, text: str) -> str:
        return f"echo:{text}"

    @reg.tool("danger", "A dangerous op.",
              {"type": "object", "properties": {}}, approval="dangerous")
    def danger(ctx) -> str:
        return "did-danger"

    return reg


@pytest.fixture
def harness(tmp_path):
    db = Database(tmp_path / "t.db")
    tools = make_tools()
    return db, tools


def build_loop(db, tools, llm, max_iterations=8) -> AgentLoop:
    from pathlib import Path
    cfg = SimpleNamespace(
        root=Path("."),
        default_provider="fake", default_model="fake-model",
        max_iterations=max_iterations, context_window=64_000,
        compression_threshold=0.8, approval=SimpleNamespace(mode="never"),
    )
    loop = AgentLoop(cfg, FakeProviders(), llm, tools, db)
    return loop


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def _resp(text="", tool_calls=None):
    return ModelResponse(text=text, tool_calls=tool_calls or [],
                         finish_reason="stop", usage=Usage(3, 5),
                         model="fake-model")


def collect(loop, **kw):
    events = []

    async def _go():
        async for ev in loop.run(**kw):
            events.append(ev)
        return events

    import asyncio
    return asyncio.run(_go())


def test_plain_text_turn(harness):
    db, tools = harness
    llm = ScriptedLLM([_resp("hello world")])
    loop = build_loop(db, tools, llm)
    sid = db.create_session()
    events = collect(loop, session_id=sid, user_input="hi", system="sys")
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert text == "hello world"
    assert any(isinstance(e, RunFinished) and e.reason == "stop" for e in events)


def test_tool_call_then_final_answer(harness):
    db, tools = harness
    call = ToolCall(id="c1", name="echo", arguments={"text": "abc"},
                    raw_arguments='{"text":"abc"}')
    llm = ScriptedLLM([_resp(tool_calls=[call]), _resp("final")])
    loop = build_loop(db, tools, llm)
    sid = db.create_session()
    events = collect(loop, session_id=sid, user_input="run it", system="sys")

    from aisha.core.events import ToolCallFinished
    finished = [e for e in events if isinstance(e, ToolCallFinished)]
    assert finished and finished[0].result == "echo:abc"
    # two model calls made
    assert len(llm.calls) == 2
    # the tool result is fed back into the 2nd model call
    roles = [m["role"] for m in llm.calls[1]["messages"]]
    assert "tool" in roles


def test_tool_schemas_passed_to_model(harness):
    db, tools = harness
    llm = ScriptedLLM([_resp("hi")])
    loop = build_loop(db, tools, llm)
    sid = db.create_session()
    collect(loop, session_id=sid, user_input="x", system="sys")
    names = {s["name"] for s in llm.calls[0]["tools"]}
    assert {"echo", "danger"} <= names


def test_iteration_cap(harness):
    db, tools = harness
    # always requests another tool call → should hit max_iterations
    call = ToolCall(id="c1", name="echo", arguments={"text": "loop"},
                    raw_arguments='{"text":"loop"}')
    llm = ScriptedLLM([_resp(tool_calls=[call]) for _ in range(50)])
    loop = build_loop(db, tools, llm, max_iterations=3)
    sid = db.create_session()
    events = collect(loop, session_id=sid, user_input="loop", system="sys")
    assert any(isinstance(e, RunFinished) and e.reason == "max_iterations"
               for e in events)


def test_persist_false_skips_history(harness):
    db, tools = harness
    llm = ScriptedLLM([_resp("a"), _resp("b")])
    loop = build_loop(db, tools, llm)
    sid = db.create_session()
    collect(loop, session_id=sid, user_input="one", system="sys", persist=False)
    collect(loop, session_id=sid, user_input="two", system="sys", persist=False)
    # nothing persisted
    assert db.message_count(sid) == 0


def test_history_persisted_when_requested(harness):
    db, tools = harness
    llm = ScriptedLLM([_resp("answer")])
    loop = build_loop(db, tools, llm)
    sid = db.create_session()
    collect(loop, session_id=sid, user_input="question", system="sys")
    hist = db.history(sid)
    assert [m["role"] for m in hist] == ["user", "assistant"]


def test_unknown_provider_ref_errors(harness):
    db, tools = harness

    class BoomProviders:
        def resolve(self, ref=None):
            raise ProviderError("no such model")

    llm = ScriptedLLM([_resp("x")])
    from pathlib import Path
    cfg = SimpleNamespace(root=Path("."), default_provider="fake", default_model="m",
                          max_iterations=3, context_window=64000,
                          compression_threshold=0.8,
                          approval=SimpleNamespace(mode="never"))
    loop = AgentLoop(cfg, BoomProviders(), llm, tools, db)
    sid = db.create_session()
    events = collect(loop, session_id=sid, user_input="x", system="sys")
    from aisha.core.events import ErrorEvent
    assert any(isinstance(e, ErrorEvent) for e in events)
    assert any(isinstance(e, RunFinished) and e.reason == "error" for e in events)


def test_run_silent_collects_text(harness):
    db, tools = harness
    llm = ScriptedLLM([_resp("the final answer")])
    loop = build_loop(db, tools, llm)
    sid = db.create_session()
    import asyncio
    out = asyncio.run(loop.run_silent(session_id=sid, user_input="q",
                                      system="sys"))
    assert out == "the final answer"
