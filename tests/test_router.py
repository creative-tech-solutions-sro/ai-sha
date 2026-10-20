"""Backbone router: task classification, candidate ordering, fallback stream."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest

from aisha.backbones.base import BackboneRequest, Health
from aisha.backbones.router import BackboneRouter, classify
from aisha.core.events import ErrorEvent, RunFinished, TextDelta


# ---------------------------------------------------------------------------
# classify()
# ---------------------------------------------------------------------------

def test_classify_code_task():
    assert classify("fix the failing python test in loop.py") == "code"
    assert classify("refactor this function") == "code"


def test_classify_research_task():
    assert classify("research the latest news on batteries") == "research"
    assert classify("find out which library is fastest") == "research"


def test_classify_docs_task():
    assert classify("draft a summary report of the doc") == "docs"


def test_classify_messaging_task():
    assert classify("message the team about the deploy") == "messaging"


def test_classify_default_when_no_keywords():
    assert classify("hello there") == "default"
    assert classify("") == "default"


def test_classify_keyword_count_wins():
    # two research keywords beat one code keyword
    assert classify("research and compare the sources vs this code fix") \
        == "research"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class EventBackbone:
    """A backbone that yields proper AISHA events (never raises)."""

    def __init__(self, id: str, healthy: bool = True, fail: bool = False):
        self.id = id
        self.label = id.title()
        self.healthy = healthy
        self.fail = fail          # stream() emits ErrorEvent (contract)
        self.calls = 0

    async def health(self) -> Health:
        return Health(
            ok=self.healthy,
            version="1.0" if self.healthy else "",
            detail="ok" if self.healthy else "down",
        )

    async def stream(self, req: BackboneRequest) -> AsyncIterator:
        self.calls += 1
        if self.fail:
            # backbones signal failure by emitting ErrorEvent, not by raising
            yield ErrorEvent(f"{self.id} exploded")
            yield RunFinished(reason="error", session_id=req.session_id)
            return
        yield TextDelta(f"from-{self.id}:")
        yield RunFinished(reason="stop", session_id=req.session_id)

    async def aclose(self) -> None:
        pass


@pytest.fixture
def router_cfg(cfg):
    cfg.router = {
        "code": "opencode",
        "research": "odysseus",
        "default": "native",
    }
    return cfg


def make_router(cfg, backbones: dict) -> BackboneRouter:
    return BackboneRouter(cfg, backbones)


async def _collect(coro_iter) -> list:
    events = []
    async for ev in coro_iter:
        events.append(ev)
    return events


def _text(events) -> str:
    return "".join(e.text for e in events if isinstance(e, TextDelta))


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# candidates()
# ---------------------------------------------------------------------------

def test_candidates_respects_router_map(router_cfg):
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode"),
        "odysseus": EventBackbone("odysseus"),
        "hermes": EventBackbone("hermes"),
    }
    r = make_router(router_cfg, backbones)
    assert r.candidates("code")[0] == "opencode"
    assert r.candidates("research the latest sources")[0] == "odysseus"
    # native is always the safety net
    assert "native" in r.candidates("code")


def test_candidates_unknown_task_defaults_native(router_cfg):
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode"),
    }
    r = make_router(router_cfg, backbones)
    assert r.candidates("gibberish zz")[0] == "native"


def test_candidates_hint_backbone_id_wins(router_cfg):
    """An explicit backbone hint (CLI --backbone) must be tried first."""
    backbones = {
        "native": EventBackbone("native"),
        "hermes": EventBackbone("hermes"),
        "opencode": EventBackbone("opencode"),
    }
    r = make_router(router_cfg, backbones)
    assert r.candidates("fix the bug", hint="hermes")[0] == "hermes"
    assert r.candidates("hello", hint="opencode")[0] == "opencode"


def test_candidates_hint_task_name(router_cfg):
    """hint may also be a task name — it maps through [router]."""
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode"),
        "odysseus": EventBackbone("odysseus"),
    }
    r = make_router(router_cfg, backbones)
    assert r.candidates("hello", hint="research")[0] == "odysseus"


def test_candidates_disabled_backbone_excluded(router_cfg):
    cfg = router_cfg
    cfg.backbones = {
        "opencode": SimpleNamespace(enabled=False),
        "hermes": SimpleNamespace(enabled=True),
    }
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode", healthy=True),
        "hermes": EventBackbone("hermes"),
    }
    r = make_router(cfg, backbones)
    assert "opencode" not in r.candidates("code")
    assert "opencode" not in r.backbones


# ---------------------------------------------------------------------------
# stream() + fallback
# ---------------------------------------------------------------------------

def test_stream_uses_mapped_backbone(router_cfg):
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode"),
    }
    r = make_router(router_cfg, backbones)
    req = BackboneRequest(prompt="fix the bug", session_id="s1")
    events = _run(_collect(r.stream(req)))
    assert _text(events) == "from-opencode:"
    assert backbones["opencode"].calls == 1
    assert backbones["native"].calls == 0
    assert any(isinstance(e, RunFinished) and e.reason == "stop"
               for e in events)


def test_stream_skips_unhealthy_backbone(router_cfg):
    """health() == not ok → the backbone is skipped without calling stream()."""
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode", healthy=False),
    }
    r = make_router(router_cfg, backbones)
    req = BackboneRequest(prompt="fix the bug", session_id="s1")
    events = _run(_collect(r.stream(req)))
    assert _text(events) == "from-native:"
    assert backbones["opencode"].calls == 0
    assert backbones["native"].calls == 1


def test_stream_falls_back_when_backbone_errors(router_cfg):
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode", fail=True),
    }
    r = make_router(router_cfg, backbones)
    req = BackboneRequest(prompt="fix the bug", session_id="s1")
    events = _run(_collect(r.stream(req)))
    # opencode emitted ErrorEvent → native answered
    assert _text(events) == "from-native:"
    assert any(isinstance(e, ErrorEvent) for e in events)   # the failure, noted
    assert backbones["opencode"].calls == 1
    assert backbones["native"].calls == 1
    assert any(isinstance(e, RunFinished) and e.reason == "stop"
               for e in events)


def test_stream_all_fail_yields_error(router_cfg):
    backbones = {
        "native": EventBackbone("native", fail=True),
        "opencode": EventBackbone("opencode", fail=True),
    }
    r = make_router(router_cfg, backbones)
    req = BackboneRequest(prompt="fix the bug", session_id="s1")
    events = _run(_collect(r.stream(req)))
    errors = [e for e in events if isinstance(e, ErrorEvent)]
    assert errors and "all backbones failed" in errors[-1].message
    assert any(isinstance(e, RunFinished) and e.reason == "error"
               for e in events)


def test_summary_lists_backbones(router_cfg):
    backbones = {
        "native": EventBackbone("native"),
        "opencode": EventBackbone("opencode"),
        "hermes": EventBackbone("hermes"),
    }
    r = make_router(router_cfg, backbones)
    rows = r.summary()
    assert {row["id"] for row in rows} == {"native", "opencode", "hermes"}
    by_id = {row["id"]: row for row in rows}
    assert by_id["opencode"]["label"] == "Opencode"
