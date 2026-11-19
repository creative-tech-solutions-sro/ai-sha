"""Tests for Phase 4 core/memory.py — memory store, skill distillation,
subagent orchestration."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.core.memory import (
    MemoryEntry, MemoryStore, Skill, distill_skill, load_skill,
    spawn_subagent, merge_agent_results,
)


# ---------------------------------------------------------------------------
# MemoryStore
# ---------------------------------------------------------------------------


def test_write_and_query_memory(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    mid = store.write_memory("global", "the sky is blue",
                             tags=("color", "sky"), confidence=0.9,
                             source="user")
    assert mid

    results = store.query_memory(scope="global")
    assert len(results) == 1
    assert results[0].entry == "the sky is blue"
    assert results[0].scope == "global"
    assert results[0].tags == ("color", "sky")
    assert results[0].confidence == 0.9


def test_query_memory_by_scope(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    store.write_memory("global", "global fact", tags=("g",))
    store.write_memory("project", "project fact", tags=("p",))
    store.write_memory("bot:coder", "coder fact", tags=("c",))

    g = store.query_memory(scope="global")
    assert len(g) == 1 and g[0].entry == "global fact"

    p = store.query_memory(scope="project")
    assert len(p) == 1 and p[0].entry == "project fact"

    all_ = store.query_memory()
    assert len(all_) == 3


def test_query_memory_full_text(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    store.write_memory("global", "the quick brown fox jumps")
    store.write_memory("global", "lazy dog sleeps")

    res = store.query_memory(filter_query="fox")
    assert len(res) == 1
    assert "fox" in res[0].entry


def test_query_memory_tags_filter(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    store.write_memory("global", "alpha", tags=("a", "b"))
    store.write_memory("global", "beta", tags=("b", "c"))
    store.write_memory("global", "gamma", tags=("c",))

    res = store.query_memory(tags=("b",))
    assert len(res) == 2  # alpha and beta both have tag "b"

    res = store.query_memory(tags=("a", "b"))
    assert len(res) == 1  # only alpha has both


def test_query_memory_confidence_floor(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    store.write_memory("global", "high", confidence=0.9)
    store.write_memory("global", "low", confidence=0.2)

    res = store.query_memory(min_confidence=0.5)
    assert len(res) == 1
    assert res[0].entry == "high"


def test_query_memory_limit(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    for i in range(5):
        store.write_memory("global", f"item {i}")

    res = store.query_memory(limit=2)
    assert len(res) == 2


def test_update_memory(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    mid = store.write_memory("global", "v1", confidence=0.5)
    ok = store.update_memory(mid, entry="v2", confidence=0.9)
    assert ok is True
    entry = store.get(mid)
    assert entry is not None
    assert entry.entry == "v2"
    assert entry.confidence == 0.9

    ok = store.update_memory("nonexistent", entry="x")
    assert ok is False


def test_list_scopes(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    store.write_memory("global", "a")
    store.write_memory("project", "b")
    store.write_memory("bot:coder", "c")
    scopes = store.list_scopes()
    assert set(scopes) == {"global", "project", "bot:coder"}


# ---------------------------------------------------------------------------
# Skill distillation
# ---------------------------------------------------------------------------


def test_distill_skill_writes_file(tmp_path: Path) -> None:
    events = [
        {"type": "tool_call_started", "name": "read_file",
         "arguments": {"path": "main.py"}},
        {"type": "tool_call_finished", "name": "read_file",
         "result": "print('hello')"},
        {"type": "tool_call_started", "name": "edit_file",
         "arguments": {"path": "main.py", "old_string": "print('hello')",
                       "new_string": "print('world')"}},
    ]
    skill = distill_skill("traj-123", "refactor_greeting",
                          ("greeting", "hello"), events,
                          skills_dir=str(tmp_path / "skills"),
                          root=tmp_path)
    assert skill.name == "refactor_greeting"
    assert skill.triggers == ("greeting", "hello")
    assert skill.path.endswith("refactor_greeting.md")
    assert (tmp_path / "skills" / "refactor_greeting.md").is_file()
    text = skill.path.read_text(encoding="utf-8") if False else \
        (tmp_path / "skills" / "refactor_greeting.md").read_text(encoding="utf-8")
    assert "refactor_greeting" in text
    assert "read_file" in text
    assert "edit_file" in text


def test_load_skill(tmp_path: Path) -> None:
    skill = distill_skill("traj-1", "my_skill", ("foo", "bar"), [],
                          skills_dir=str(tmp_path / "skills"), root=tmp_path)
    loaded = load_skill("my_skill", skills_dir=str(tmp_path / "skills"),
                        root=tmp_path)
    assert loaded is not None
    assert loaded.name == "my_skill"
    assert loaded.triggers == ("foo", "bar")


def test_load_skill_missing(tmp_path: Path) -> None:
    assert load_skill("nonexistent", skills_dir=str(tmp_path / "skills"),
                      root=tmp_path) is None


# ---------------------------------------------------------------------------
# Subagent orchestration
# ---------------------------------------------------------------------------


def test_spawn_subagent() -> None:
    res = spawn_subagent("reviewer", "review the login flow",
                         tool_allowlist=("read_file", "grep_search"))
    assert res.agent_id
    assert res.role == "reviewer"
    assert res.ok is True
    assert "review the login flow" in res.result


def test_spawn_subagent_empty_brief() -> None:
    res = spawn_subagent("reviewer", "")
    assert res.ok is False
    assert "empty" in res.error


def test_merge_agent_results_concatenate() -> None:
    from aisha.core.memory import SubagentResult
    r1 = SubagentResult("a", "coder", True, "wrote function foo")
    r2 = SubagentResult("b", "reviewer", True, "looks good")
    merged = merge_agent_results([r1, r2], strategy="concatenate")
    assert merged["ok"] is True
    assert "wrote function foo" in merged["merged"]
    assert "looks good" in merged["merged"]
    assert merged["agent_count"] == 2


def test_merge_agent_results_first_ok() -> None:
    from aisha.core.memory import SubagentResult
    r1 = SubagentResult("a", "coder", False, "", error="boom")
    r2 = SubagentResult("b", "reviewer", True, "approved")
    merged = merge_agent_results([r1, r2], strategy="first_ok")
    assert merged["ok"] is True
    assert merged["merged"] == "approved"


def test_merge_agent_results_all_fail() -> None:
    from aisha.core.memory import SubagentResult
    r1 = SubagentResult("a", "coder", False, "", error="boom")
    merged = merge_agent_results([r1], strategy="concatenate")
    assert merged["ok"] is False
    assert "boom" in merged["error"]
