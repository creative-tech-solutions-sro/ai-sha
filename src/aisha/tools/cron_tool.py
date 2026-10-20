"""Builtin tools: cron job management (agent jobs, not shell jobs)."""

from __future__ import annotations

from .registry import REGISTRY


@REGISTRY.tool(
    "cron_add",
    "Schedule a recurring agent task for a bot. Schedule is either "
    "'every N minutes', 'every N hours' or a 5-field cron expression "
    "(min hour dom mon dow). The job runs as the bot and delivers to "
    "deliver_to (e.g. '#general' or 'cli').",
    {
        "type": "object",
        "properties": {
            "schedule": {"type": "string", "description": "e.g. 'every 30 minutes' or '0 7 * * 1-5'"},
            "prompt": {"type": "string", "description": "Task prompt for the bot to run"},
            "deliver_to": {"type": "string", "default": "cli",
                           "description": "Where to deliver the result: 'cli' or '#channel'"},
            "bot": {"type": "string",
                    "description": "Bot to run the job (defaults to you)"},
        },
        "required": ["schedule", "prompt"],
    },
    approval="dangerous",
)
def cron_add(ctx, schedule: str, prompt: str, deliver_to: str = "cli",
             bot: str | None = None) -> str:
    if ctx.cron is None:
        return "[cron unavailable] scheduler not wired"
    job = ctx.cron.add(bot=bot or ctx.bot or ctx.config.default_provider,
                       schedule=schedule, prompt=prompt, deliver_to=deliver_to)
    return (f"Job {job['id']} scheduled: {job['schedule']} "
            f"(next run {job.get('next_run', '?')})")


@REGISTRY.tool(
    "cron_list",
    "List scheduled agent jobs (id, bot, schedule, next run, prompt).",
    {"type": "object", "properties": {}},
    approval="never",
)
def cron_list(ctx) -> str:
    if ctx.cron is None:
        return "[cron unavailable] scheduler not wired"
    jobs = ctx.cron.jobs()
    if not jobs:
        return "[no cron jobs]"
    lines = [f"- {j['id']} bot=@{j['bot']} '{j['schedule']}' next={j.get('next_run') or '-'}"
             f"\n    {j['prompt'][:120]}" for j in jobs]
    return "# Scheduled jobs\n" + "\n".join(lines)
