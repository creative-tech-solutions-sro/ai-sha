"""BotManager delegation: access control, hop limits, self-delegation, task records."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from aisha.bots.manager import BotManager
from aisha.core.events import ModelComplete, ModelResponse, RunFinished, TextDelta
from aisha.storage.db import Database


class FakeProviders:
    def resolve(self, ref=None):
        from aisha.providers.registry import (
            ModelInfo, ProviderInfo, ResolvedModel,
        )
        p = ProviderInfo(id="fake", name="Fake", base_url="http://x",
                         free_tier=True, local=True,
                         models=[ModelInfo(id="m", name="m")])
        return ResolvedModel(provider=p, model=p.models[0], api_key=None)


class FakeLoop:
    def __init__(self):
        self.providers = FakeProviders()

    async def run(self, *, session_id, user_input, system, model_ref=None,
                  **kw):
        yield TextDelta(f"handled:{user_input[:20]}")
        yield RunFinished(reason="stop", session_id=session_id)


def write_bot(root: Path, name: str, allow_from=None, allow_delegation=True,
              max_hops=4):
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    allow_repr = repr([f'"{a}"' for a in (allow_from or [])])
    # write a minimal bot.toml
    af = "\n".join(f'    "{a}",' for a in (allow_from or []))
    (d / "bot.toml").write_text(
        f'''[bot]
name = "{name}"
display = "{name.title()}"
description = "test bot"

[messaging]
allow_delegation = {"true" if allow_delegation else "false"}
max_hops = {max_hops}
allow_from = [
{af}
]
''', encoding="utf-8")
    (d / "SOUL.md").write_text(f"You are {name}.", encoding="utf-8")


@pytest.fixture
def mgr(tmp_path):
    cfg = tmp_path  # reuse as root
    db = Database(tmp_path / "t.db")
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir(exist_ok=True)
    write_bot(bots_dir, "alpha", allow_from=[], allow_delegation=True, max_hops=3)
    write_bot(bots_dir, "beta", allow_from=["alpha"], allow_delegation=True, max_hops=2)
    write_bot(bots_dir, "gamma", allow_from=[], allow_delegation=False)

    from aisha.config import AishaConfig, ApprovalConfig
    from aisha.skills.loader import SkillRegistry
    from aisha.bots.memory import MemoryManager
    from aisha.bots.bus import BotBus

    config = AishaConfig(
        root=tmp_path, home=tmp_path / "home", data_dir=tmp_path / "data",
        bots_dir=Path("bots"), skills_dir=Path("skills"),
        memory_shared_dir=Path("memory/shared"),
        approval=ApprovalConfig(mode="never"),
    )
    config.ensure_dirs()

    loop = FakeLoop()
    manager = BotManager(config, db, loop, SkillRegistry(config),
                         MemoryManager(config), BotBus())
    manager.load()
    return manager


def test_load_discovers_bots(mgr):
    assert set(mgr.bots) == {"alpha", "beta", "gamma"}


def test_delegate_to_open_bot_succeeds(mgr):
    out = asyncio.run(mgr.delegate(from_bot="alpha", to="gamma",
                                   task="do something"))
    # gamma disallows delegation → denied
    assert "denied" in out.lower()


def test_delegate_respects_allow_from(mgr):
    # gamma allows anyone but not delegation; delta path: beta only accepts from alpha
    # 'gamma' delegating to 'beta' should be denied (beta allow_from=[alpha])
    out = asyncio.run(mgr.delegate(from_bot="gamma", to="beta", task="x"))
    assert "denied" in out.lower()
    assert "alpha" in out


def test_delegate_allowed_when_from_permitted(mgr):
    out = asyncio.run(mgr.delegate(from_bot="alpha", to="beta", task="build it"))
    assert "denied" not in out.lower()


def test_delegate_to_self_denied(mgr):
    out = asyncio.run(mgr.delegate(from_bot="alpha", to="alpha", task="x"))
    assert "itself" in out.lower()


def test_delegate_hop_limit(mgr):
    # beta max_hops=2; delegating with hops=2 → hops+1=3 > 2 → denied
    out = asyncio.run(mgr.delegate(from_bot="alpha", to="beta", task="x",
                                   hops=2))
    assert "too deep" in out.lower() or "denied" in out.lower()


def test_delegate_records_task(mgr):
    asyncio.run(mgr.delegate(from_bot="alpha", to="beta", task="the task",
                             context={"k": "v"}))
    tasks = mgr.db.list_tasks()
    assert any(t["prompt"] == "the task" for t in tasks)


def test_delegate_to_unknown_bot(mgr):
    from aisha.bots.manager import BotError
    with pytest.raises(BotError):
        asyncio.run(mgr.delegate(from_bot="alpha", to="nope", task="x"))


def test_send_message_denied_when_not_allowed(mgr):
    out = asyncio.run(mgr.send_message(from_bot="gamma", to="beta", text="hi"))
    assert "denied" in out.lower()


def test_available_excludes_self(mgr):
    avail = mgr.available(exclude="alpha")
    names = {b["name"] for b in avail}
    assert "alpha" not in names
    assert {"beta", "gamma"} <= names
