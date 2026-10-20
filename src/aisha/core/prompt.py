"""Tiered prompt assembly (Hermes-inspired: stable → context → volatile).

Stable   : identity/master prompt + tool guidance + skill index (never changes
           mid-conversation — keeps provider prompt caching intact)
Context  : project context files (AISHA.md / AGENTS.md / SOUL.md extras)
Volatile : memory blocks, timestamps, session hints
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_IDENTITY = """\
You are AISHA (Autonomous Intelligent Super Human Assistant) — a proactive,
tool-using assistant that runs locally with access to files, shell, the web,
and a fleet of specialist bots.

Operating principles:
- Be direct and useful; prefer doing over describing.
- Use tools whenever they get a better answer than guessing.
- Delegate to specialist bots when a task matches their skills (see bot list).
- Never fabricate tool results; report failures honestly.
- Keep responses concise unless depth is requested.
"""

TOOL_GUIDANCE = """\
# Tool use
- Call one tool per turn when possible; wait for its result before continuing.
- Shell/file-write tools may require user approval — if denied, adapt.
- Use `delegate` for tasks that fit another bot's skills; use `send_message`
  for quick peer questions. Use `skill(id)` to load a skill's full instructions.
"""

SKILL_HEADER = "# Skills available (call skill(id) to load the full instructions)\n"


@dataclass
class PromptContext:
    """Inputs for one prompt build."""
    master_prompt: str = DEFAULT_IDENTITY
    skill_index: list[tuple[str, str]] = field(default_factory=list)  # (id, description)
    context_text: str = ""
    memory_text: str = ""
    bot_name: str = ""
    include_tool_guidance: bool = True
    timestamp: bool = True


class PromptBuilder:
    def build(self, ctx: PromptContext) -> str:
        stable_parts = [ctx.master_prompt.strip()]
        if ctx.include_tool_guidance:
            stable_parts.append(TOOL_GUIDANCE.strip())
        if ctx.skill_index:
            lines = [SKILL_HEADER.strip()]
            lines += [f"- {sid}: {desc}" for sid, desc in ctx.skill_index]
            stable_parts.append("\n".join(lines))
        stable = "\n\n".join(stable_parts)

        parts = [stable]
        if ctx.context_text.strip():
            parts.append("# Project context\n" + ctx.context_text.strip())
        volatile: list[str] = []
        if ctx.bot_name:
            volatile.append(f"# Active bot persona: {ctx.bot_name}")
        if ctx.memory_text.strip():
            volatile.append("# Memory\n" + ctx.memory_text.strip())
        if ctx.timestamp:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            volatile.append(f"# Now\n{now}")
        if volatile:
            parts.append("\n\n".join(volatile))
        return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Context file discovery (project tier)
# ---------------------------------------------------------------------------

CONTEXT_FILES = ("AISHA.md", "AGENTS.md", "CLAUDE.md", "SOUL.md")
CONTEXT_MAX_CHARS = 12_000


def load_context_file(root: Path, max_chars: int = CONTEXT_MAX_CHARS) -> str:
    for name in CONTEXT_FILES:
        p = root / name
        if p.is_file():
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if len(text) > max_chars:
                text = text[:max_chars] + "\n…[context truncated]"
            return text
    return ""
