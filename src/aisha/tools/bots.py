"""Builtin tools: bot discovery, peer messaging, task delegation."""

from __future__ import annotations

from .registry import REGISTRY


def _manager(ctx):
    if ctx.manager is None:
        return None
    return ctx.manager


@REGISTRY.tool(
    "bots_list",
    "List the other bots available in this harness: name, role, model and "
    "skills. Use to decide who to delegate to.",
    {"type": "object", "properties": {}},
    approval="never",
)
def bots_list(ctx) -> str:
    m = _manager(ctx)
    if m is None:
        return "[no bot manager] you are running without the bot engine"
    bots = m.available(exclude=ctx.bot)
    if not bots:
        return "[no other bots] you are the only bot loaded"
    lines = []
    for b in bots:
        skills = ", ".join(b.get("skills", [])) or "none"
        lines.append(f"- @{b['name']} ({b.get('display', '')}) "
                     f"model={b.get('model', '?')}\n    skills: {skills}")
    return "# Other bots\n" + "\n".join(lines)


@REGISTRY.tool(
    "send_message",
    "Send a quick message to another bot (or a channel like '#general') and "
    "get its reply. For structured work with deliverables use delegate instead.",
    {
        "type": "object",
        "properties": {
            "to": {"type": "string", "description": "Bot name (e.g. '@coder') or '#channel'"},
            "message": {"type": "string", "description": "Message text"},
        },
        "required": ["to", "message"],
    },
    approval="never",
)
async def send_message(ctx, to: str, message: str) -> str:
    m = _manager(ctx)
    if m is None:
        return "[no bot manager] messaging unavailable"
    reply = await m.send_message(from_bot=ctx.bot, to=to.strip(),
                                 text=message, thread_id=ctx.extra.get("thread_id", ""))
    return reply


@REGISTRY.tool(
    "delegate",
    "Delegate a task to another bot. The target bot runs it with its own "
    "persona and skills, and returns a result. Set wait=false to fire-and-"
    "forget (returns a task id you can report to the user).",
    {
        "type": "object",
        "properties": {
            "to": {"type": "string", "description": "Target bot name, e.g. '@coder'"},
            "task": {"type": "string", "description": "Complete task description with all needed context"},
            "context": {"type": "string",
                        "description": "Optional JSON string with extra context"},
            "wait": {"type": "boolean", "default": True,
                     "description": "Wait for the result (true) or dispatch async (false)"},
        },
        "required": ["to", "task"],
    },
    approval="never",
)
async def delegate(ctx, to: str, task: str, context: str | None = None,
                   wait: bool = True) -> str:
    m = _manager(ctx)
    if m is None:
        return "[no bot manager] delegation unavailable"
    import json as _json
    ctx_obj: dict = {}
    if context:
        try:
            parsed = _json.loads(context)
            ctx_obj = parsed if isinstance(parsed, dict) else {"data": parsed}
        except _json.JSONDecodeError:
            ctx_obj = {"note": context}
    return await m.delegate(
        from_bot=ctx.bot, to=to.strip(), task=task, context=ctx_obj,
        wait=bool(wait), parent_thread=ctx.extra.get("thread_id", ""),
    )
