"""Builtin tools: skill loading + approval-gated skill proposal."""

from __future__ import annotations

from .registry import REGISTRY


@REGISTRY.tool(
    "skill",
    "Load the full instructions of a skill by id (see the skill index in your "
    "system prompt). Returns the SKILL.md body.",
    {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Skill id, e.g. 'web-research'"},
        },
        "required": ["id"],
    },
    approval="never",
)
def skill(ctx, id: str) -> str:  # noqa: A002 — model-facing param name
    if ctx.skills is None:
        return "[skills unavailable] no skill registry wired"
    s = ctx.skills.get(id)
    if s is None:
        available = ", ".join(sid for sid, _ in ctx.skills.index(include_drafts=False))
        return f"[unknown skill '{id}'] available: {available}"
    if s.draft:
        return f"[skill '{id}' is a draft awaiting approval]"
    return f"# Skill: {s.id} (v{s.version})\n{s.body}"


@REGISTRY.tool(
    "propose_skill",
    "Propose a new skill from something you learned. The skill is saved as a "
    "DRAFT and only becomes active after the user approves it "
    "(`aisha skill approve <name>`). Use for reusable procedures.",
    {
        "type": "object",
        "properties": {
            "name": {"type": "string",
                     "description": "Short kebab-case id, e.g. 'release-notes'"},
            "description": {"type": "string",
                            "description": "One line: when should this skill be used"},
            "content": {"type": "string",
                        "description": "Full SKILL.md body (procedure, gotchas, examples)"},
        },
        "required": ["name", "description", "content"],
    },
    approval="never",
)
def propose_skill(ctx, name: str, description: str, content: str) -> str:
    if ctx.skills is None:
        return "[skills unavailable] no skill registry wired"
    path = ctx.skills.create_draft(name, description, content, bot=ctx.bot)
    return (f"Draft skill saved for approval: {name}\n"
            f"User activates it with: aisha skill approve {name}\n"
            f"({path})")
