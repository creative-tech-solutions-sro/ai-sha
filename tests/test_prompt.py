"""Prompt builder: stable→context→volatile tiering, context-file discovery."""

from __future__ import annotations

from pathlib import Path

from aisha.core.prompt import (
    DEFAULT_IDENTITY,
    PromptBuilder,
    PromptContext,
    load_context_file,
)


def test_stable_tier_includes_identity_and_tool_guidance():
    prompt = PromptBuilder().build(PromptContext(timestamp=False))
    assert "You are AISHA" in prompt
    assert "# Tool use" in prompt


def test_stable_tier_lists_skills():
    ctx = PromptContext(
        skill_index=[("web-research", "Research topics."),
                     ("code-review", "Review code.")],
        timestamp=False,
    )
    prompt = PromptBuilder().build(ctx)
    assert "web-research: Research topics." in prompt
    assert "code-review: Review code." in prompt
    assert "skill(id)" in prompt


def test_context_tier_section():
    ctx = PromptContext(context_text="Use pytest for tests.", timestamp=False)
    prompt = PromptBuilder().build(ctx)
    assert "# Project context" in prompt
    assert "Use pytest for tests." in prompt


def test_volatile_tier_bot_name_memory_timestamp():
    ctx = PromptContext(
        bot_name="Coordinator",
        memory_text="User prefers short answers.",
        timestamp=True,
    )
    prompt = PromptBuilder().build(ctx)
    assert "# Active bot persona: Coordinator" in prompt
    assert "# Memory" in prompt
    assert "User prefers short answers." in prompt
    assert "# Now" in prompt


def test_no_tool_guidance_when_disabled():
    ctx = PromptContext(include_tool_guidance=False, timestamp=False)
    prompt = PromptBuilder().build(ctx)
    assert "# Tool use" not in prompt


def test_tier_ordering_stable_before_context_before_volatile():
    ctx = PromptContext(
        context_text="CTXMARK",
        memory_text="MEMMARK",
        bot_name="bot",
        timestamp=False,
    )
    prompt = PromptBuilder().build(ctx)
    stable_pos = prompt.index("You are AISHA")
    ctx_pos = prompt.index("CTXMARK")
    mem_pos = prompt.index("MEMMARK")
    assert stable_pos < ctx_pos < mem_pos


def test_load_context_file_priority(tmp_path: Path):
    # AISHA.md wins over AGENTS.md
    (tmp_path / "AISHA.md").write_text("from AISHA.md", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("from AGENTS.md", encoding="utf-8")
    assert load_context_file(tmp_path) == "from AISHA.md"


def test_load_context_file_falls_back(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text("from AGENTS.md", encoding="utf-8")
    assert load_context_file(tmp_path) == "from AGENTS.md"


def test_load_context_file_missing_returns_empty(tmp_path: Path):
    assert load_context_file(tmp_path) == ""


def test_load_context_file_truncates_long(tmp_path: Path):
    (tmp_path / "AISHA.md").write_text("x" * 20000, encoding="utf-8")
    text = load_context_file(tmp_path, max_chars=100)
    assert len(text) < 200
    assert "[context truncated]" in text


def test_default_identity_is_stable():
    # stable tier must not drift mid-conversation (prompt-caching invariant)
    a = PromptBuilder().build(PromptContext(timestamp=False))
    b = PromptBuilder().build(PromptContext(timestamp=False))
    assert a == b
    assert DEFAULT_IDENTITY.strip() in a
