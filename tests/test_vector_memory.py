"""ChromaDB vector memory + harness agent sync tests.

Unit-level coverage for:
  * VectorMemory status / add / search / ingest (skipped if chromadb absent)
  * harness agent discovery (SOUL.md layouts, skills, memory)
  * harness → AISHA bot import (soul + skills + memory + provenance)
  * background install status shape
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.core.harness_sync import (
    copy_agent_to_bot,
    discover_agents,
    sync_all,
    sync_memory,
    validate_root,
)
from aisha.core.vector_memory import (
    VectorMemory,
    chroma_status,
    install_status,
)

HAS_CHROMA, CHROMA_VER = chroma_status()
needs_chroma = pytest.mark.skipif(not HAS_CHROMA,
                                  reason="chromadb not installed")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def make_harness(root: Path) -> Path:
    """Build a fake Hermes-style harness with two agents."""
    for name in ("scout", "coder"):
        d = root / "agents" / name
        d.mkdir(parents=True)
        (d / "SOUL.md").write_text(
            f"# {name}\nYou are {name}, a specialist.\n",
            encoding="utf-8")
        sk = d / "skills" / "grep-fast"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text(
            "---\nname: grep-fast\ndescription: fast grep\n---\nbody\n",
            encoding="utf-8")
        mem = d / "memory"
        mem.mkdir()
        (mem / "notes.md").write_text(
            f"{name} prefers tabs over spaces", encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# VectorMemory
# ---------------------------------------------------------------------------

def test_status_shape(cfg) -> None:
    st = VectorMemory(cfg).status()
    for key in ("installed", "version", "enabled", "path", "count",
                "collections", "error"):
        assert key in st
    assert "chroma" in st["path"]


def test_disabled_by_default(cfg) -> None:
    assert VectorMemory(cfg).enabled is False
    assert cfg.vector_enabled is False
    assert cfg.harness == {}


@needs_chroma
def test_add_search_roundtrip(cfg) -> None:
    vm = VectorMemory(cfg)
    vm.clear()
    vid = vm.add("The launch code for project AISHA is 4-8-15-16-23-42",
                 source="unit-test")
    assert vid
    # duplicate add is idempotent (same content → same id)
    vid2 = vm.add("The launch code for project AISHA is 4-8-15-16-23-42",
                  source="unit-test")
    assert vid2 == vid
    assert vm.count() == 1

    hits = vm.search("what is the launch code", k=3)
    assert hits, "semantic search returned nothing"
    assert "launch code" in hits[0]["text"]
    assert hits[0]["source"] == "unit-test"
    vm.clear()


@needs_chroma
def test_ingest_file_chunks_and_metadata(cfg, tmp_path) -> None:
    vm = VectorMemory(cfg)
    vm.clear()
    f = tmp_path / "notes.md"
    f.write_text("# Preferences\n\nThe user likes dark mode.\n",
                 encoding="utf-8")
    assert vm.ingest_file(f, source="aisha:shared",
                          metadata={"agent": "scout"})
    hits = vm.search("dark mode preference", k=3)
    assert hits
    assert hits[0]["source"] == "aisha:shared"
    vm.clear()


def test_install_status_shape() -> None:
    st = install_status()
    assert st["state"] in ("idle", "running", "done", "failed")
    assert isinstance(st["log"], list)


# ---------------------------------------------------------------------------
# harness discovery
# ---------------------------------------------------------------------------

def test_discover_agents(tmp_path) -> None:
    root = make_harness(tmp_path / "hermes")
    agents = discover_agents(root)
    assert [a["name"] for a in agents] == ["coder", "scout"]
    coder = agents[0]
    assert coder["skills"] == ["grep-fast"]
    assert coder["memory_files"] == ["notes.md"]
    assert "You are coder" in coder["soul"]
    assert "specialist" in coder["description"]


def test_discover_agents_missing_dir(tmp_path) -> None:
    assert discover_agents(tmp_path / "nope") == []


def test_validate_root(tmp_path) -> None:
    root = make_harness(tmp_path / "hermes")
    ok = validate_root(root)
    assert ok["ok"] and ok["agents"] == 2
    bad = validate_root(tmp_path / "empty")
    assert not bad["ok"]


def test_flat_layout_agent(tmp_path) -> None:
    root = tmp_path / "solo"
    root.mkdir()
    (root / "SOUL.md").write_text("# solo\nI work alone.\n", encoding="utf-8")
    agents = discover_agents(root)
    assert len(agents) == 1
    assert agents[0]["name"] == "solo"


# ---------------------------------------------------------------------------
# agent import (harness → AISHA bots)
# ---------------------------------------------------------------------------

def test_copy_agent_to_bot(cfg, tmp_path) -> None:
    root = make_harness(tmp_path / "hermes")
    agents = discover_agents(root)
    bots_dir = cfg.resolve(cfg.bots_dir)

    res = copy_agent_to_bot(agents[0], bots_dir, "hermes")   # coder
    assert res["ok"], res
    bot = bots_dir / "coder"
    assert (bot / "SOUL.md").is_file()
    assert (bot / "skills" / "grep-fast" / "SKILL.md").is_file()
    assert (bot / "memory" / "notes.md").is_file()
    toml = (bot / "bot.toml").read_text(encoding="utf-8")
    assert 'source = "harness:hermes"' in toml

    # re-sync from the same harness is allowed (updates in place)
    res2 = copy_agent_to_bot(agents[0], bots_dir, "hermes")
    assert res2["ok"], res2

    # a foreign bot with the same name is never clobbered
    other = bots_dir / "scout"
    other.mkdir()
    (other / "bot.toml").write_text('[bot]\nname = "scout"\n', encoding="utf-8")
    res3 = copy_agent_to_bot(agents[1], bots_dir, "hermes")
    assert not res3["ok"]
    assert "already exists" in res3["error"]


def test_imported_bot_loads(cfg, tmp_path) -> None:
    from aisha.bots.manifest import load_bot

    root = make_harness(tmp_path / "hermes")
    agents = discover_agents(root)
    copy_agent_to_bot(agents[0], cfg.resolve(cfg.bots_dir), "hermes")
    bot = load_bot(cfg.resolve(cfg.bots_dir) / "coder")
    assert bot is not None
    assert bot.source == "harness:hermes"
    assert "specialist" in bot.master_prompt


# ---------------------------------------------------------------------------
# memory sync (harness → ChromaDB)
# ---------------------------------------------------------------------------

@needs_chroma
def test_sync_memory_from_harness(cfg, tmp_path) -> None:
    root = make_harness(tmp_path / "hermes")
    vm = VectorMemory(cfg)
    vm.clear()
    res = sync_memory(vm, {"hermes": str(root)})
    assert res["added"] == 2, res
    assert "harness:hermes" in res["sources"]
    hits = vm.search("tabs over spaces", k=3)
    assert hits
    assert hits[0]["agent"] in ("coder", "scout")
    vm.clear()


@needs_chroma
def test_sync_all_includes_shared_memory(cfg, tmp_path) -> None:
    root = make_harness(tmp_path / "hermes")
    cfg.harness = {"hermes": str(root)}
    shared = cfg.resolve(cfg.memory_shared_dir)
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "prefs.md").write_text("User drinks espresso at 7am.",
                                     encoding="utf-8")
    vm = VectorMemory(cfg)
    vm.clear()
    res = sync_all(vm, cfg, bot_names=())
    assert res["added"] == 3, res          # 2 harness + 1 shared
    assert "aisha:shared" in res["sources"]
    assert res["total"] >= 3
    vm.clear()
