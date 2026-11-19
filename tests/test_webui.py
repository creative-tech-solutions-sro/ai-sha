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
    """Mimics BotManager — loads real bot dirs from disk, records run_turn."""

    def __init__(self, cfg=None) -> None:
        self.cfg = cfg
        self.bots: dict[str, Any] = {}
        self.turns: list[str] = []
        if cfg is not None:
            self.load()

    def load(self) -> dict[str, Any]:
        from aisha.bots.manifest import load_bots

        if self.cfg is not None:
            self.bots = load_bots(self.cfg.resolve(self.cfg.bots_dir))
        return self.bots

    def get(self, name: str) -> Any:
        key = str(name).strip().lstrip("@")
        if key not in self.bots:
            raise KeyError(key)
        return self.bots[key]

    def available(self) -> list[dict[str, Any]]:
        return [{"name": n, "display": b.display, "model": b.model_ref or "default",
                 "skills": ["summarize"] if n == "helper" else [],
                 "description": b.description, "max_hops": 4}
                for n, b in self.bots.items()]

    async def run_turn(self, bot: str, prompt: str, **kwargs: Any):
        self.turns.append(bot)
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
        self.manager = FakeManager(cfg)
        self.cron = Scheduler(cfg, self.db, self.manager)  # type: ignore[arg-type]
        self.skills = FakeSkills()
        self.providers = FakeProviders()
        self.llm = None

    def system_prompt(self) -> str:
        return "you are AISHA"

    def router(self) -> FakeRouter:
        return FakeRouter()


HELPER_TOML = (
    '[bot]\n'
    'name = "helper"\n'
    'display = "Helper"\n'
    'description = "helps"\n'
    '\n'
    '[model]\n'
    'provider = "nvidia_nim"\n'
    'model = "nvidia/nemotron-3-ultra-550b-a55b"\n'
)


@pytest.fixture
def server(cfg):
    bot_dir = cfg.resolve(cfg.bots_dir) / "helper"
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.toml").write_text(HELPER_TOML, encoding="utf-8")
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
    for key in ("version", "bots", "groups", "cron", "tasks", "providers",
                "models", "backbones", "keys"):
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


# ---------------------------------------------------------------------------
# bot builder
# ---------------------------------------------------------------------------


def _frames(raw: str) -> list[dict[str, Any]]:
    import json

    return [json.loads(line[6:]) for line in raw.split("\n")
            if line.startswith("data: ")]


def test_bot_create(base: str, cfg) -> None:
    r = httpx.post(base + "/api/bot/create", timeout=10, json={
        "name": "scribe", "display": "Scribe", "description": "writes",
        "provider": "nvidia_nim", "model": "stepfun-ai/step-5-preview",
        "skills": ["summarize"], "max_hops": 2, "prompt": "You are scribe."})
    assert r.status_code == 200 and r.json()["ok"] is True
    bdir = cfg.resolve(cfg.bots_dir) / "scribe"
    assert (bdir / "bot.toml").is_file()
    assert (bdir / "SOUL.md").is_file()
    assert "You are scribe." in (bdir / "SOUL.md").read_text(encoding="utf-8")
    state = httpx.get(base + "/api/state", timeout=10).json()
    names = [b["name"] for b in state["bots"]]
    assert "scribe" in names and "helper" in names
    scribe = next(b for b in state["bots"] if b["name"] == "scribe")
    assert scribe["provider"] == "nvidia_nim"
    assert scribe["model_id"] == "stepfun-ai/step-5-preview"
    assert scribe["description"] == "writes"


def test_bot_create_invalid_name(base: str) -> None:
    r = httpx.post(base + "/api/bot/create", timeout=10,
                   json={"name": "Bad Name!"})
    assert r.status_code == 400


def test_bot_create_duplicate(base: str) -> None:
    r = httpx.post(base + "/api/bot/create", timeout=10,
                   json={"name": "helper"})
    assert r.status_code == 400


def test_bot_update_and_soul(base: str, cfg) -> None:
    httpx.post(base + "/api/bot/create", timeout=10, json={
        "name": "scribe", "display": "Scribe", "skills": [], "prompt": "v1"})
    r = httpx.post(base + "/api/bot/update", timeout=10, json={
        "name": "scribe", "display": "Scribe2", "max_hops": 6,
        "allow_delegation": False, "prompt": "v2 soul"})
    assert r.status_code == 200 and r.json()["ok"] is True
    state = httpx.get(base + "/api/state", timeout=10).json()
    scribe = next(b for b in state["bots"] if b["name"] == "scribe")
    assert scribe["display"] == "Scribe2"
    assert scribe["allow_delegation"] is False
    soul = httpx.get(base + "/api/bot/soul", params={"name": "scribe"},
                     timeout=10)
    assert soul.json()["content"].strip() == "v2 soul"


def test_bot_update_unknown_400(base: str) -> None:
    r = httpx.post(base + "/api/bot/update", timeout=10,
                   json={"name": "ghost", "display": "Ghost"})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# groups
# ---------------------------------------------------------------------------


def _mk_group(base: str, name: str = "team", members: tuple[str, ...] = ("helper",),
              mode: str = "all") -> httpx.Response:
    return httpx.post(base + "/api/group/save", timeout=10, json={
        "name": name, "display": "Team", "description": "test room",
        "members": list(members), "reply_mode": mode})


def test_group_create_state_update_delete(base: str, cfg) -> None:
    r = _mk_group(base)
    assert r.status_code == 200 and r.json()["created"] is True
    gfile = cfg.root / "groups" / "team" / "group.toml"
    assert gfile.is_file()
    state = httpx.get(base + "/api/state", timeout=10).json()
    g = next(x for x in state["groups"] if x["name"] == "team")
    assert g["members"] == ["helper"] and g["reply_mode"] == "all"

    r = _mk_group(base, mode="mention")
    assert r.json()["created"] is False
    state = httpx.get(base + "/api/state", timeout=10).json()
    g = next(x for x in state["groups"] if x["name"] == "team")
    assert g["reply_mode"] == "mention"

    r = httpx.delete(base + "/api/group/team", timeout=10)
    assert r.json()["removed"] is True
    assert not gfile.exists()
    state = httpx.get(base + "/api/state", timeout=10).json()
    assert all(x["name"] != "team" for x in state["groups"])


def test_group_needs_members(base: str) -> None:
    r = httpx.post(base + "/api/group/save", timeout=10,
                   json={"name": "lonely", "members": []})
    assert r.status_code == 400


def test_group_bad_mode(base: str) -> None:
    r = httpx.post(base + "/api/group/save", timeout=10,
                   json={"name": "weird", "members": ["helper"],
                         "reply_mode": "yolo"})
    assert r.status_code == 400


def test_group_chat_mention_routing(base: str, server: WebUIServer) -> None:
    _mk_group(base, mode="mention")
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "@helper hi team", "group": "team"}) as r:
        raw = r.read().decode("utf-8")
    evs = _frames(raw)
    types = [e["type"] for e in evs]
    assert types[-1] == "done"
    gt = next(e for e in evs if e["type"] == "group_targets")
    assert gt["targets"] == ["helper"]
    bs = next(e for e in evs if e["type"] == "bot_start")
    assert bs["bot"] == "helper"
    assert "bot helper says: @helper hi team" in raw
    assert server.app.manager.turns == ["helper"]


def test_group_chat_no_mention_hints(base: str, server: WebUIServer) -> None:
    _mk_group(base, mode="mention")
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "anyone there?", "group": "team"}) as r:
        raw = r.read().decode("utf-8")
    evs = _frames(raw)
    types = [e["type"] for e in evs]
    assert "no @mention" in raw
    assert "bot_start" not in types
    assert server.app.manager.turns == []
    assert types[-1] == "done"


def test_group_chat_all_mode(base: str, server: WebUIServer) -> None:
    _mk_group(base, mode="all")
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "thoughts?", "group": "team"}) as r:
        raw = r.read().decode("utf-8")
    evs = _frames(raw)
    gt = next(e for e in evs if e["type"] == "group_targets")
    assert gt["targets"] == ["helper"]
    assert server.app.manager.turns == ["helper"]


def test_group_chat_unknown_group(base: str) -> None:
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "hi", "group": "nope"}) as r:
        raw = r.read().decode("utf-8")
    assert "unknown group" in raw
    assert '"done"' in raw


def test_group_history_persists_sender(base: str, server: WebUIServer) -> None:
    _mk_group(base)
    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "hello all", "group": "team"}) as r:
        r.read()
    r = httpx.get(base + "/api/history", params={"group": "team"}, timeout=10)
    assert r.status_code == 200
    msgs = r.json()["messages"]
    assert msgs[0]["role"] == "user" and msgs[0]["content"] == "hello all"
    assert msgs[1]["role"] == "assistant" and msgs[1]["name"] == "helper"
    assert "bot helper says" in msgs[1]["content"]


# ---------------------------------------------------------------------------
# multi-device auth (LAN bind + pairing)
# ---------------------------------------------------------------------------


@pytest.fixture
def lan_server(cfg):
    """Server bound to all interfaces with device auth required."""
    app = FakeApp(cfg)
    srv = WebUIServer(app, host="0.0.0.0", port=0, require_auth=True)
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture
def lan_base(lan_server: WebUIServer) -> str:
    from aisha.auth import lan_ip

    ip = lan_ip()
    if not ip:
        pytest.skip("no non-loopback interface available")
    return f"http://{ip}:{lan_server.port}"


def _pair(base_lan: str, server: WebUIServer) -> tuple[str, str]:
    """Redeem a fresh pairing code from the loopback side; returns (code, token)."""
    r = httpx.post(f"http://127.0.0.1:{server.port}/api/pair", timeout=10)
    assert r.status_code == 200
    code = r.json()["code"]
    r = httpx.get(f"{base_lan}/auth/connect/{code}",
                  headers={"Accept": "application/json"}, timeout=10)
    assert r.status_code == 200
    return code, r.json()["token"]


def test_lan_state_requires_token(lan_base: str) -> None:
    r = httpx.get(lan_base + "/api/state", timeout=10)
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized"


def test_lan_spa_shell_open(lan_base: str) -> None:
    # the static shell stays reachable so the pairing screen can render
    r = httpx.get(lan_base + "/", timeout=10)
    assert r.status_code == 200
    assert "pairing" in r.text


def test_lan_pair_flow_token_header(lan_base: str, lan_server: WebUIServer) -> None:
    _, token = _pair(lan_base, lan_server)
    r = httpx.get(lan_base + "/api/state",
                  headers={"X-Aisha-Token": token}, timeout=10)
    assert r.status_code == 200
    assert "bots" in r.json()


def test_lan_pair_code_single_use(lan_base: str, lan_server: WebUIServer) -> None:
    code, _ = _pair(lan_base, lan_server)
    r = httpx.get(f"{lan_base}/auth/connect/{code}",
                  headers={"Accept": "application/json"}, timeout=10)
    assert r.status_code == 403


def test_lan_connect_html_page(lan_base: str, lan_server: WebUIServer) -> None:
    r = httpx.post(f"http://127.0.0.1:{lan_server.port}/api/pair", timeout=10)
    code = r.json()["code"]
    r = httpx.get(f"{lan_base}/auth/connect/{code}", timeout=10)   # browser path
    assert r.status_code == 200
    assert "aisha_token" in r.text and "location.replace" in r.text


def test_lan_devices_revoke(lan_base: str, lan_server: WebUIServer) -> None:
    _, token = _pair(lan_base, lan_server)
    hdr = {"X-Aisha-Token": token}
    r = httpx.get(lan_base + "/api/devices", headers=hdr, timeout=10)
    assert r.status_code == 200
    devices = r.json()["devices"]
    assert len(devices) == 1
    r = httpx.delete(lan_base + f"/api/devices/{devices[0]['id']}",
                     headers=hdr, timeout=10)
    assert r.json()["revoked"] is True
    r = httpx.get(lan_base + "/api/state", headers=hdr, timeout=10)
    assert r.status_code == 401


def test_lan_chat_sse_with_token(lan_base: str, lan_server: WebUIServer) -> None:
    _, token = _pair(lan_base, lan_server)
    with httpx.stream("POST", lan_base + "/api/chat", timeout=15,
                      headers={"X-Aisha-Token": token},
                      json={"prompt": "hi"}) as r:
        assert r.status_code == 200
        raw = r.read().decode("utf-8")
    assert '"done"' in raw


# ---------------------------------------------------------------------------
# checkpoint endpoints + ref expansion through chat (loopback, no auth)


def _server_root(server: WebUIServer):
    return server.app.config.root

def test_checkpoints_list_rollback(base: str, server: WebUIServer) -> None:
    root = _server_root(server)
    f = root / "seed.txt"
    f.write_text("original content")

    from aisha.checkpoints import CheckpointStore
    cp_id = CheckpointStore(root).snapshot([f], reason="seed")

    # list endpoint
    r = httpx.get(base + "/api/checkpoints", timeout=10)
    assert r.status_code == 200
    ids = [c["id"] for c in r.json()["checkpoints"]]
    assert cp_id in ids

    # modify then rollback
    f.write_text("changed content")
    assert f.read_text() == "changed content"
    r = httpx.post(base + "/api/rollback", timeout=10,
                   json={"id": cp_id})
    assert r.status_code == 200
    assert "seed.txt" in r.json()["restored"]
    assert f.read_text() == "original content"


def test_checkpoint_rollback_unknown(base: str) -> None:
    r = httpx.post(base + "/api/rollback", timeout=10,
                   json={"id": "nope"})
    assert r.status_code == 404


def test_chat_expands_file_ref(base: str, server: WebUIServer) -> None:
    root = _server_root(server)
    (root / "todo.txt").write_text("fix the login bug")

    with httpx.stream("POST", base + "/api/chat", timeout=15,
                      json={"prompt": "read @todo.txt"}) as r:
        assert r.status_code == 200
        raw = r.read().decode("utf-8")
    # ref expansion ran -> status frame reports the attached ref
    assert "attached 1 ref" in raw and "todo.txt" in raw



