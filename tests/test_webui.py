"""Desktop client API tests — a FakeApp shaped like cli.App behind WebUIServer.

These exercise the HTTP/SSE surface (state, chat stream, cron, history,
static UI) without needing a live LLM or API keys.
"""

from __future__ import annotations

from typing import Any, AsyncIterator

import httpx
import pytest

from aisha.core.events import (
    RunFinished,
    StatusEvent,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
)
from aisha.cron.scheduler import Scheduler
from aisha.storage.db import Database
from aisha.webui import WebUIServer


# ---------------------------------------------------------------------------
# fakes shaped like cli.App
# ---------------------------------------------------------------------------


class FakeLoop:
    """Mimics AgentLoop.run — yields canned events, records the call."""

    def __init__(self) -> None:
        self.last_kwargs: dict[str, Any] | None = None

    async def run(self, **kwargs: Any) -> AsyncIterator[Any]:
        self.last_kwargs = kwargs
        yield StatusEvent("thinking hard")
        yield ToolCallStarted(id="t1", name="read_file", arguments={"path": "x.txt"})
        yield ToolCallFinished(id="t1", name="read_file", result="file contents",
                               duration_ms=3)
        yield TextDelta("hello ")
        yield TextDelta("world")
        yield RunFinished(reason="stop", session_id=kwargs.get("session_id", ""))


class FakeManager:
    def __init__(self) -> None:
        self.bots: dict[str, Any] = {}

    def available(self) -> list[dict[str, Any]]:
        return [{"name": "helper", "display": "Helper", "model": "nvidia_nim:x",
                  "skills": ["summarize"], "description": "helps", "max_hops": 4}]

    async def run_turn(self, bot: str, prompt: str, **kwargs: Any):
        yield TextDelta(f"bot {bot} says: {prompt}")
        yield RunFinished(reason="stop")

    async def send_message(self, from_bot: str, to: str, text: str) -> str:
        return f"{to} received: {text}"


class FakeSkills:
    def scan(self) -> list[Any]:
        return []

    def drafts(self) -> list[Any]:
        return []


class FakeRouter:
    backbones: dict[str, Any] = {}


class FakeProviders:
    def enabled(self) -> list[Any]:
        return []

    def list_models(self, provider: str | None = None,
                    free_only: bool = False) -> list[tuple[Any, Any]]:
        return []


class FakeApp:
    """Just enough App surface for WebUIServer."""

    def __init__(self, cfg) -> None:
        self.config = cfg
        self.config.ensure_dirs()
        self.db = Database(cfg.data_dir / "aisha.db")
        self.loop = FakeLoop()
        self.manager = FakeManager()
        self.cron = Scheduler(cfg, self.db, self.manager)  # type: ignore[arg-type]
        self.skills = FakeSkills()
        self.providers = FakeProviders()
        self.llm = None

    def system_prompt(self) -> str:
        return "you are AISHA"

    def router(self) -> FakeRouter:
        return FakeRouter()


@pytest.fixture
def server(cfg):
    app = FakeApp(cfg)
    srv = WebUIServer(app, port=0)
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture
def base(server: WebUIServer) -> str:
    return f"http://127.0.0.1:{server.port}"


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------


def test_index_served(base: str) -> None:
    r = httpx.get(base + "/", timeout=10)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "AISHA" in r.text


def test_ping(base: str) -> None:
    r = httpx.get(base + "/api/ping", timeout=10)
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_state_shape(base: str) -> None:
    r = httpx.get(base + "/api/state", timeout=10)
    assert r.status_code == 200
    data = r.json()
    for key in ("version", "bots", "cron", "tasks", "providers", "models",
                "backbones", "keys"):
        assert key in data
    assert data["bots"][0]["name"] == "helper"
    assert data["default_model"].startswith("nvidia_nim:")


def test_unknown_api_404(base: str) -> None:
    r = httpx.get(base + "/api/nope", timeout=10)
    assert r.status_code == 404


def test_chat_sse_native(base: str, server: WebUIServer) -> None:
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "hi there"}) as r:
        assert r.status_code == 200
        assert "text/event-stream" in r.headers["content-type"]
        raw = r.read().decode("utf-8")
    frames = [line[6:] for line in raw.split("\n")
              if line.startswith("data: ")]
    import json
    events = [json.loads(f) for f in frames]
    types = [e["type"] for e in events]
    assert "tool_start" in types and "tool_end" in types
    assert "".join(e["text"] for e in events if e["type"] == "text") \
        == "hello world"
    assert types[-1] == "done"
    # the real loop kwargs got the system prompt + session
    assert server.app.loop.last_kwargs["system"] == "you are AISHA"
    assert server.app.loop.last_kwargs["session_id"]


def test_chat_sse_bot_persona(base: str) -> None:
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "ping", "bot": "@helper"}) as r:
        raw = r.read().decode("utf-8")
    assert "bot helper says: ping" in raw


def test_chat_empty_prompt(base: str) -> None:
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "   "}) as r:
        raw = r.read().decode("utf-8")
    assert "empty prompt" in raw
    assert '"done"' in raw


def test_cron_add_list_delete(base: str) -> None:
    r = httpx.post(base + "/api/cron", timeout=10,
                   json={"bot": "helper", "schedule": "0 9 * * *",
                         "prompt": "morning report"})
    assert r.status_code == 200
    job = r.json()["job"]
    assert job["prompt"] == "morning report"

    state = httpx.get(base + "/api/state", timeout=10).json()
    assert any(j["id"] == job["id"] for j in state["cron"])

    r = httpx.delete(base + f"/api/cron/{job['id']}", timeout=10)
    assert r.json()["removed"] is True
    state = httpx.get(base + "/api/state", timeout=10).json()
    assert not any(j["id"] == job["id"] for j in state["cron"])


def test_cron_bad_schedule(base: str) -> None:
    r = httpx.post(base + "/api/cron", timeout=10,
                   json={"bot": "main", "schedule": "banana o'clock",
                         "prompt": "x"})
    assert r.status_code == 400


def test_bot_send(base: str) -> None:
    r = httpx.post(base + "/api/bot/send", timeout=10,
                   json={"to": "@helper", "text": "hello bot"})
    assert r.status_code == 200
    assert "helper received: hello bot" in r.json()["reply"]


def test_history_roundtrip(base: str, server: WebUIServer) -> None:
    # run one chat turn so the loop persists messages, then read them back
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "remember me"}) as r:
        r.read()
    r = httpx.get(base + "/api/history?bot=", timeout=10)
    assert r.status_code == 200
    msgs = r.json()["messages"]
    # FakeLoop doesn't persist; the endpoint must still answer cleanly
    assert isinstance(msgs, list)


def test_cors_preflight(base: str) -> None:
    r = httpx.options(base + "/api/chat", timeout=10)
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "*"


def test_event_to_dict_mapping() -> None:
    from aisha.core.events import Usage, UsageEvent
    from aisha.webui import event_to_dict

    assert event_to_dict(TextDelta("x"))["text"] == "x"
    assert event_to_dict(StatusEvent("m"))["message"] == "m"
    ev = event_to_dict(UsageEvent(Usage(10, 20)))
    assert (ev["in"], ev["out"]) == (10, 20)
    assert event_to_dict(RunFinished("stop", "s"))["type"] == "finished"
