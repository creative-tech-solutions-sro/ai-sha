"""AISHA command-line interface.

Wires the whole harness together (config → providers → loop → tools → bots →
cron → backbones) and exposes every subsystem as a subcommand. The default
`aisha` with no args starts the chat REPL.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .backbones.base import BackboneRequest
from .backbones.hermes import HermesBackbone
from .backbones.native import NativeBackbone
from .backbones.odysseus import OdysseusBackbone
from .backbones.opencode_v2 import OpenCodeBackbone
from .backbones.router import BackboneRouter, classify
from .bots.bus import BotBus
from .bots.manager import BotManager
from .bots.memory import MemoryManager
from .config import AishaConfig, load_config
from .core.events import (
    ErrorEvent,
    Event,
    RunFinished,
    StatusEvent,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    UsageEvent,
)
from .core.loop import AgentLoop
from .core.prompt import DEFAULT_IDENTITY, PromptBuilder, load_context_file
from .cron.scheduler import Scheduler
from .providers.client import LLMClient
from .providers.health import HealthResult, test_all, test_provider
from .providers.registry import ProviderRegistry
from .skills.loader import SkillRegistry
from .storage.db import Database
from .tools.registry import ToolContext, ToolRegistry, load_builtin_tools


def _make_console() -> Console:
    # legacy Windows consoles default to cp1252 and choke on ✓/→/• —
    # force UTF-8 on the streams so rich renders correctly
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass
    return Console()


console = _make_console()


# ---------------------------------------------------------------------------
# App: dependency wiring
# ---------------------------------------------------------------------------


class App:
    """Holds every subsystem so subcommands can reach what they need."""

    def __init__(self, root: Path | None = None, yes: bool = False):
        self.config: AishaConfig = load_config(root)
        self.config.ensure_dirs()
        self.yes = yes

        self.db = Database(self.config.data_dir / "aisha.db")
        self.providers = ProviderRegistry(self.config)
        self.llm = LLMClient(self.providers)
        self.tools: ToolRegistry = load_builtin_tools()
        self.skills = SkillRegistry(self.config)
        self.memory = MemoryManager(self.config)
        self.bus = BotBus()

        self.loop = AgentLoop(self.config, self.providers, self.llm, self.tools, self.db)
        self.prompt_builder = PromptBuilder()

        self.manager = BotManager(
            self.config, self.db, self.loop, self.skills, self.memory,
            self.bus, self.prompt_builder,
        )
        self.manager.load()
        self.skills.scan()

        self.cron = Scheduler(self.config, self.db, self.manager)
        # wire cron into bots so cron_add/cron_list work inside turns
        self.manager.cron = self.cron

        self._session_allow: set[str] = set()
        self._router: BackboneRouter | None = None

    # -- tool context ---------------------------------------------------
    def tool_ctx(self, bot: str = "", thread: str = "dm",
                 interactive: bool = True) -> ToolContext:
        from .hooks import tool_extras
        return ToolContext(
            config=self.config,
            cwd=self.config.root,
            bot=bot,
            interactive=interactive,
            approve=self._approve if interactive else self._auto_approve,
            db=self.db,
            manager=self.manager,
            cron=self.cron,
            skills=self.skills,
            extra={"thread_id": thread, **tool_extras(self.config.root)},
        )

    # -- system prompt (shared by CLI chat and the desktop client) -----
    def system_prompt(self) -> str:
        from .core.prompt import PromptContext
        # A configured master prompt overrides the built-in identity so the
        # model answers per the user's own persona (e.g. never reveals the
        # underlying model when asked "who are you").
        master = (self.config.master_prompt or "").strip() or DEFAULT_IDENTITY
        ctx = PromptContext(
            master_prompt=master,
            skill_index=self.skills.index(),
            context_text=load_context_file(self.config.root),
            memory_text=self.memory.shared_text(),
        )
        return self.prompt_builder.build(ctx)

    # -- approval -------------------------------------------------------
    async def _approve(self, tool: str, args: dict[str, Any]) -> bool:
        if self.yes or tool in self._session_allow:
            return True
        arg_preview = ", ".join(f"{k}={str(v)[:60]}" for k, v in
                                list(args.items())[:4])
        console.print(Panel(
            f"[bold yellow]Tool requests approval:[/]\n"
            f"[cyan]{tool}[/]({arg_preview})\n\n"
            f"[dim]y=allow  s=allow all for session  n=deny[/]",
            title="approval", border_style="yellow"))
        choice = console.input("[bold]approve? [/]").strip().lower()
        if choice in ("s", "session"):
            self._session_allow.add(tool)
            return True
        return choice in ("y", "yes")

    async def _auto_approve(self, tool: str, args: dict[str, Any]) -> bool:
        return self.yes

    # -- backbones ------------------------------------------------------
    def router(self) -> BackboneRouter:
        if self._router is None:
            backbones: dict[str, Any] = {
                "native": NativeBackbone(self.loop, self.config),
                "opencode": OpenCodeBackbone(self.config),
                "hermes": HermesBackbone(self.config),
                "odysseus": OdysseusBackbone(self.config),
            }
            self._router = BackboneRouter(self.config, backbones)
        return self._router

    # -- streaming renderer --------------------------------------------
    async def render(self, events, title: str = "", show_usage: bool = True):
        """Consume an event stream, printing as it goes. Returns final text."""
        parts: list[str] = []
        if title:
            console.print(f"[dim]→ {title}[/]")
        async for ev in events:
            if isinstance(ev, TextDelta):
                parts.append(ev.text)
                console.print(ev.text, end="", highlight=False)
            elif isinstance(ev, StatusEvent):
                console.print(f"[dim blue]· {ev.message}[/]")
            elif isinstance(ev, ToolCallStarted):
                from .tools.registry import REGISTRY
                spec = REGISTRY.get(ev.name)
                mark = "⚠" if spec and spec.dangerous else "›"
                console.print(
                    f"[dim]{mark} tool [cyan]{ev.name}[/]"
                    f"({_fmt_args(ev.arguments)})[/]")
            elif isinstance(ev, ToolCallFinished):
                icon = "✗" if ev.is_error else ("⊘" if ev.denied else "✓")
                color = "red" if ev.is_error else ("yellow" if ev.denied else "green")
                first = (ev.result or "").strip().splitlines()
                preview = first[0][:160] if first else ""
                console.print(
                    f"[dim {color}]{icon} {ev.name} ({ev.duration_ms}ms) "
                    f"{preview}[/]")
            elif isinstance(ev, UsageEvent):
                if show_usage:
                    console.print(
                        f"[dim]  tokens in={ev.usage.input_tokens} "
                        f"out={ev.usage.output_tokens}[/]")
            elif isinstance(ev, ErrorEvent):
                console.print(f"[bold red]error:[/] {ev.message}")
            elif isinstance(ev, RunFinished):
                if ev.reason not in ("stop",):
                    console.print(f"[dim]({ev.reason})[/]")
        if parts:
            console.print()
        return "".join(parts).strip()


def _fmt_args(args: dict[str, Any], limit: int = 80) -> str:
    out = ", ".join(f"{k}={str(v)[:40]}" for k, v in list(args.items())[:3])
    return out if len(out) <= limit else out[:limit] + "…"


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_chat(app: App, args) -> int:
    return asyncio.run(_chat_async(app, args))


async def _chat_async(app: App, args) -> int:
    model = args.model or f"{app.config.default_provider}:{app.config.default_model}"
    backbone = args.backbone or "native"
    bot = (args.bot or "").lstrip("@")

    cfg = console.print(Panel.fit(
        f"[bold]AISHA[/] v{__version__}\n"
        f"model: [cyan]{model}[/]   backbone: [cyan]{backbone}[/]"
        + (f"   bot: [magenta]{bot}[/]" if bot else "")
        + f"\n[dim]root: {app.config.root}  ·  "
          f"approval: {app.config.approval.mode}  ·  "
          f"type /help, /bots, /quit[/]",
        border_style="blue"))

    while True:
        try:
            user = console.input("\n[bold green]you>[/] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\n[dim]bye[/]")
            return 0
        if not user:
            continue
        if user in ("/quit", "/exit", "/q"):
            return 0
        if user == "/help":
            console.print("[dim]/help /bots /skills /model <ref> /backbone <id> "
                          "/new /quit[/]")
            continue
        if user == "/bots":
            _print_bots(app)
            continue
        if user == "/skills":
            _print_skills(app)
            continue
        if user == "/new":
            app.db.create_session(bot=bot, channel="dm")
            console.print("[dim]started a new session[/]")
            continue
        if user.startswith("/model "):
            model = user.split(None, 1)[1].strip()
            console.print(f"[dim]model → {model}[/]")
            continue
        if user.startswith("/backbone "):
            backbone = user.split(None, 1)[1].strip()
            console.print(f"[dim]backbone → {backbone}[/]")
            continue
        if user == "/rollback":
            _cmd_rollback(app, "")
            continue
        if user.startswith("/rollback "):
            _cmd_rollback(app, user.split(None, 1)[1].strip())
            continue

        # @file / @url context references (Hermes-style inline expansion)
        from .refs import expand_refs
        user, refs = await expand_refs(user, app.config.root)
        if refs:
            console.print(f"[dim]attached {len(refs)} ref"
                          f"{'s' if len(refs) > 1 else ''}: "
                          + ", ".join(refs) + "[/]")

        session_id = app.db.get_or_create_session(bot, "dm")
        try:
            if bot:
                events = app.manager.run_turn(
                    bot, user, thread="dm",
                    approve=app._approve, interactive=True)
            elif backbone == "native":
                events = app.loop.run(
                    session_id=session_id, user_input=user,
                    system=_main_system(app), model_ref=model,
                    tool_ctx=app.tool_ctx(), backbone="native")
            else:
                events = app.router().stream(
                    BackboneRequest(
                        prompt=user, session_id=session_id, model=model,
                        system=_main_system(app),
                        meta={"tool_ctx": app.tool_ctx()}),
                    hint=backbone if backbone != "auto" else None)
            await app.render(events)
        except KeyboardInterrupt:
            console.print("[dim]interrupted[/]")
        except Exception as exc:  # noqa: BLE001
            console.print(f"[bold red]cli error:[/] {type(exc).__name__}: {exc}")
    return 0


def _main_system(app: App) -> str:
    return app.system_prompt()


def cmd_ask(app: App, args) -> int:
    return asyncio.run(_ask_async(app, args))


async def _ask_async(app: App, args) -> int:
    model = args.model or f"{app.config.default_provider}:{app.config.default_model}"
    bot = (args.bot or "").lstrip("@")
    if bot:
        events = app.manager.run_turn(bot, args.prompt, thread="dm",
                                      approve=app._approve,
                                      interactive=not args.yes)
    else:
        session_id = app.db.get_or_create_session(bot, "dm")
        events = app.loop.run(
            session_id=session_id, user_input=args.prompt,
            system=_main_system(app), model_ref=model,
            tool_ctx=app.tool_ctx(interactive=not args.yes),
            backbone="native")
    text = await app.render(events)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    return 0


# -- provider / model -------------------------------------------------------


def cmd_provider(app: App, args) -> int:
    if args.action == "list":
        _print_providers(app)
        return 0
    if args.action == "test":
        return asyncio.run(_provider_test_async(app, args))
    if args.action == "discover":
        return _provider_discover(app)
    console.print("[red]unknown provider action[/]")
    return 1


def _provider_discover(app: App) -> int:
    """Probe local runtimes (Ollama) and list what is installed."""
    summary = app.providers.discover_local(timeout=4.0)
    if not summary:
        console.print("[yellow]no local providers configured[/]")
        return 0
    for pid, info in summary.items():
        if not info.get("running"):
            console.print(f"[yellow]![/] {pid} not running "
                          f"[dim]{info.get('error','')}[/]")
            continue
        console.print(f"[green]✓[/] {pid} — {info['count']} model(s) found "
                      f"[dim]{info.get('url','')}[/]")
        table = Table(header_style="bold cyan", show_lines=False)
        table.add_column("model")
        table.add_column("params", justify="right")
        table.add_column("ctx", justify="right")
        table.add_column("size", justify="right")
        for m in info.get("models", []):
            size = m.get("size_bytes") or 0
            size_s = f"{size/1e9:.1f} GB" if size else "-"
            table.add_row(m["id"], m.get("params") or "-",
                          f"{m.get('context',0):,}", size_s)
        console.print(table)
    return 0


def _print_providers(app: App) -> None:
    table = Table(title="Providers", header_style="bold cyan")
    table.add_column("id")
    table.add_column("name")
    table.add_column("api")
    table.add_column("key")
    table.add_column("free")
    table.add_column("models", justify="right")
    table.add_column("local", justify="right")
    for p in app.providers.enabled():
        if p.local:
            key = "[green]not needed[/]"
        elif p.key_present:
            key = "[green]✓[/]"
        else:
            key = f"[dim]{p.api_key_env}[/]" if p.api_key_env else "-"
        disc = sum(1 for m in p.models if m.discovered)
        local_s = f"[green]{disc}[/]" if disc else (
            "[dim]-[/]" if p.local else "")
        table.add_row(p.id, p.name, p.api, key,
                      "yes" if p.free_tier else "-", str(len(p.models)),
                      local_s)
    console.print(table)
    console.print("[dim]get free keys: see .env.example · "
                  "test with: aisha provider test · "
                  "scan local runtimes: aisha provider discover[/]")


async def _provider_test_async(app: App, args) -> int:
    ids = args.providers or None
    with console.status("[dim]testing providers…[/]"):
        results = await test_all(app.providers, app.llm, ids,
                                 free_only=args.free)
    _print_health(results)
    return 0 if any(r.ok for r in results) else 1


def _print_health(results: list[HealthResult]) -> None:
    table = Table(title="Provider health", header_style="bold cyan")
    table.add_column("provider")
    table.add_column("model")
    table.add_column("status")
    table.add_column("ms", justify="right")
    table.add_column("detail")
    for r in results:
        if r.status == "ok":
            st = "[green]ok[/]"
        elif r.status == "no key":
            st = "[yellow]no key[/]"
        else:
            st = "[red]fail[/]"
        table.add_row(r.provider, r.model, st,
                      str(r.latency_ms) if r.ok else "", r.error)
    console.print(table)


def cmd_model(app: App, args) -> int:
    if args.action == "set":
        app.config.default_provider, _, app.config.default_model = \
            args.ref.partition(":")
        console.print(f"[green]default model set:[/] {args.ref}")
        console.print("[dim](persist in aisha.toml [core] default_provider/default_model)[/]")
        return 0
    table = Table(title="Models", header_style="bold cyan")
    table.add_column("provider")
    table.add_column("model id")
    table.add_column("ctx", justify="right")
    table.add_column("free")
    table.add_column("tools")
    table.add_column("src")
    rows = app.providers.list_models(args.provider, free_only=args.free)
    if getattr(args, "local", False):
        rows = [(p, m) for p, m in rows if m.discovered]
    for p, m in rows:
        if m.discovered:
            src = "[green]local[/]"
        elif p.local:
            src = "[dim]catalog[/]"
        else:
            src = ""
        table.add_row(p.id, m.id, f"{m.context // 1000}k",
                      "[green]yes[/]" if m.free else "",
                      "✓" if m.tools else "", src)
    console.print(table)
    if not getattr(args, "local", False):
        console.print("[dim]scan local runtimes: aisha provider discover[/]")
    return 0


# -- skills ------------------------------------------------------------------


def cmd_skill(app: App, args) -> int:
    app.skills.scan(reload=True)
    if args.action == "list":
        table = Table(title="Skills", header_style="bold cyan")
        table.add_column("id")
        table.add_column("scope")
        table.add_column("description")
        for s in app.skills.scan():
            if s.draft:
                continue
            table.add_row(s.id, s.scope, s.summary()[:80])
        drafts = app.skills.drafts()
        if drafts:
            console.print(table)
            console.print("[yellow]drafts awaiting approval:[/]")
            for d in drafts:
                console.print(f"  [dim]{d.id}[/] — {d.summary()[:70]}  "
                              f"[dim]({d.path.parent})[/]")
        else:
            console.print(table)
        return 0
    if args.action == "show":
        s = app.skills.get(args.id)
        if not s:
            console.print(f"[red]unknown skill '{args.id}'[/]")
            return 1
        console.print(Panel(s.body, title=f"{s.id} (v{s.version})"))
        return 0
    if args.action == "approve":
        path = app.skills.approve(args.id)
        if path:
            console.print(f"[green]approved →[/] {path}")
            return 0
        console.print(f"[red]no draft named '{args.id}'[/]")
        return 1
    if args.action == "reject":
        if app.skills.reject(args.id):
            console.print(f"[yellow]rejected draft '{args.id}'[/]")
            return 0
        console.print(f"[red]no draft named '{args.id}'[/]")
        return 1
    return 1


# -- bots --------------------------------------------------------------------


def cmd_bot(app: App, args) -> int:
    if args.action == "list":
        _print_bots(app)
        return 0
    if args.action == "show":
        try:
            b = app.manager.get(args.name)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]{exc}[/]")
            return 1
        console.print(Panel.fit(
            f"[bold magenta]@{b.name}[/] ({b.display})\n"
            f"{b.description}\n"
            f"model: [cyan]{b.model_ref or 'default'}[/]  "
            f"fallbacks: {', '.join(b.fallback) or '-'}\n"
            f"skills: {', '.join(sid for sid, _ in app.skills.index_for_bot(b.name, b.skills)) or '-'}\n"
            f"tools allow: {b.tools_allow or 'all'}  deny: {b.tools_deny or '-'}\n"
            f"accepts from: {', '.join(b.allow_from) or 'anyone'}  "
            f"delegation: {b.allow_delegation}  max_hops: {b.max_hops}",
            title="bot"))
        return 0
    if args.action == "talk":
        return asyncio.run(_bot_talk_async(app, args))
    if args.action == "send":
        return asyncio.run(_bot_send_async(app, args))
    return 1


def _cmd_rollback(app: App, cp_id: str) -> None:
    """Restore a file-change checkpoint (latest when id is empty)."""
    from rich.panel import Panel

    from .checkpoints import CheckpointStore

    store = CheckpointStore(app.config.root)
    if not cp_id:
        items = store.list()
        if not items:
            console.print("[yellow]![/] no checkpoints yet")
            return
        console.print(Panel.fit(
            "\n".join(f"[cyan]{c['id']}[/]  {c.get('reason', '')}  "
                      f"[dim]{len(c.get('files', []))} file(s)[/]"
                      for c in items[:10]),
            title="checkpoints (newest first)", border_style="blue"))
        console.print("[dim]run /rollback <id> to restore[/]")
        return
    try:
        restored = store.rollback(cp_id)
    except ValueError as exc:
        console.print(f"[red]✗[/] {exc}")
        return
    if not restored:
        console.print("[yellow]![/] checkpoint had no restorable files")
        return
    console.print(f"[green]✓[/] restored {len(restored)} file(s):")
    for rel in restored:
        console.print(f"  [dim]{rel}[/]")


def _print_bots(app: App) -> None:
    bots = app.manager.available()
    table = Table(title="Bots", header_style="bold magenta")
    table.add_column("bot")
    table.add_column("display")
    table.add_column("model")
    table.add_column("skills")
    for b in bots:
        table.add_row(f"@{b['name']}", b["display"], b["model"],
                      ", ".join(b["skills"]) or "-")
    if not bots:
        console.print("[dim]no bots loaded (add bots/<name>/bot.toml + SOUL.md)[/]")
    else:
        console.print(table)


async def _bot_talk_async(app: App, args) -> int:
    name = args.name.lstrip("@")
    try:
        bot = app.manager.get(name)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]{exc}[/]")
        return 1
    console.print(Panel.fit(
        f"[bold magenta]@{bot.name}[/] ({bot.display}) — {bot.description}\n"
        f"[dim]model: {bot.model_ref or 'default'} · /quit to leave[/]",
        border_style="magenta"))
    while True:
        try:
            user = console.input(f"\n[bold magenta]you→@{bot.name}>[/] ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if user in ("/quit", "/exit", "/q", "quit"):
            return 0
        if not user:
            continue
        events = app.manager.run_turn(bot.name, user, thread="dm",
                                      approve=app._approve, interactive=True)
        await app.render(events, title=f"@{bot.name}")
    return 0


async def _bot_send_async(app: App, args) -> int:
    reply = await app.manager.send_message(
        from_bot="user", to=args.name, text=args.message)
    console.print(Panel(reply, title=f"@{args.name.lstrip('@')} reply",
                        border_style="magenta"))
    return 0


# -- cron --------------------------------------------------------------------


def cmd_cron(app: App, args) -> int:
    if args.action == "add":
        bot = (args.bot or "").lstrip("@")
        try:
            job = app.cron.add(bot=bot or "main", schedule=args.schedule,
                               prompt=args.prompt,
                               deliver_to=args.deliver or "cli")
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        console.print(f"[green]job {job['id']}[/] {job['schedule']} "
                      f"next={job.get('next_run')}")
        return 0
    if args.action == "list":
        jobs = app.cron.jobs()
        if not jobs:
            console.print("[dim]no cron jobs[/]")
            return 0
        table = Table(title="Cron jobs", header_style="bold cyan")
        table.add_column("id")
        table.add_column("bot")
        table.add_column("schedule")
        table.add_column("next")
        table.add_column("prompt")
        for j in jobs:
            table.add_row(j["id"], f"@{j['bot']}", j["schedule"],
                          (j.get("next_run") or "-")[:16], j["prompt"][:50])
        console.print(table)
        return 0
    if args.action == "remove":
        if app.cron.remove(args.id):
            console.print(f"[yellow]removed {args.id}[/]")
            return 0
        console.print(f"[red]no job {args.id}[/]")
        return 1
    if args.action == "run":
        return asyncio.run(_cron_run_async(app, args))
    return 1


async def _cron_run_async(app: App, args) -> int:
    async def deliver(job: dict, text: str) -> None:
        console.print(Panel(text or "(empty)",
                            title=f"cron @{job['bot']} · {job['schedule']}",
                            border_style="cyan"))
    app.cron.on_result = deliver
    console.print("[dim]scheduler running — ctrl-c to stop[/]")
    try:
        await app.cron.run_forever(interval=args.interval)
    except KeyboardInterrupt:
        console.print("\n[dim]scheduler stopped[/]")
    return 0


# -- tasks -------------------------------------------------------------------


def cmd_tasks(app: App, args) -> int:
    tasks = app.db.list_tasks(status=args.status)
    if not tasks:
        console.print("[dim]no delegation tasks[/]")
        return 0
    table = Table(title="Delegation tasks", header_style="bold cyan")
    table.add_column("id")
    table.add_column("from")
    table.add_column("to")
    table.add_column("status")
    table.add_column("hops", justify="right")
    table.add_column("prompt")
    for t in tasks:
        color = {"done": "green", "failed": "red", "denied": "yellow"}.get(
            t["status"], "white")
        table.add_row(t["id"], f"@{t['from_bot']}", f"@{t['to_bot']}",
                      f"[{color}]{t['status']}[/]", str(t["hops"]),
                      t["prompt"][:50])
    console.print(table)
    return 0


# -- backbones --------------------------------------------------------------


def cmd_backbones(app: App, args) -> int:
    router = app.router()
    if args.action == "list":
        table = Table(title="Backbones", header_style="bold cyan")
        table.add_column("id")
        table.add_column("label")
        table.add_column("routes (task-types)")
        routes = {}
        for task, bb in app.config.router.items():
            routes.setdefault(bb, []).append(task)
        for b in router.summary():
            table.add_row(b["id"], b["label"],
                          ", ".join(routes.get(b["id"], [])))
        console.print(table)
        return 0
    if args.action == "test":
        return asyncio.run(_backbone_test_async(app, args))
    if args.action == "login":
        return asyncio.run(_backbone_login_async(app, args))
    if args.action == "logout":
        return asyncio.run(_backbone_logout_async(app, args))
    return 1


async def _backbone_login_async(app: App, args) -> int:
    """`aisha backbones login hermes --ip <admin-ip> [--port 9119] -u user -p pw`

    Logs in to a remote Hermes dashboard/admin endpoint (default port 9119)
    with username/password and persists the admin_* options to aisha.toml.
    """
    from .core.toml_edit import set_toml_key

    name = (args.name or "hermes").strip().lower()
    router = app.router()
    bb = router.backbones.get(name)
    if bb is None:
        console.print(f"[red]unknown backbone '{name}'[/] "
                      f"(known: {', '.join(router.backbones)})")
        return 1
    if not hasattr(bb, "remote_login"):
        console.print(f"[red]backbone '{name}' has no remote admin login[/]")
        return 1

    url = (getattr(args, "url", None) or "").strip()
    if not url:
        ip = (getattr(args, "ip", None) or "").strip()
        if ip:
            if "://" not in ip:
                ip = "http://" + ip
            port = int(getattr(args, "port", 9119) or 9119)
            from urllib.parse import urlparse
            if urlparse(ip).port is None:
                ip = f"{ip.rstrip('/')}:{port}"
            url = ip.rstrip("/")
    username = (getattr(args, "username", None) or "").strip()
    password = getattr(args, "password", None)
    if not username:
        username = (input("admin username: ") or "").strip()
    if password is None:
        password = os.environ.get("HERMES_ADMIN_PASSWORD")
        if not password:
            import getpass
            password = getpass.getpass("admin password: ")
    if not url:
        console.print("[red]--url or --ip is required[/]")
        return 1

    with console.status(f"[dim]logging in to {url} …[/]"):
        res = await bb.remote_login(url=url, username=username,
                                    password=password)
    if not res.get("ok"):
        console.print(f"[red]login failed:[/] {res.get('error', res)}")
        return 1

    # persist admin_url/admin_username into [backbones.<name>.options] in
    # aisha.toml — the PASSWORD goes only to the 0600 session file in
    # data_dir (never into the tracked config file).
    table = f"backbones.{name}.options"
    toml_path = app.config.root / "aisha.toml"
    try:
        set_toml_key(toml_path, table, "admin_url", res["url"])
        set_toml_key(toml_path, table, "admin_username", username)
        # keep the in-memory config in sync + force router rebuild
        bcfg = app.config.backbones.setdefault(
            name, type("B", (), {"id": name, "enabled": True,
                                "command": [], "url": None,
                                "options": {}})())
        bcfg.options = dict(getattr(bcfg, "options", {}) or {})
        bcfg.options["admin_url"] = res["url"]
        bcfg.options["admin_username"] = username
        if password:
            bcfg.options["admin_password"] = password
        app._router = None
    except Exception as exc:  # noqa: BLE001 — login itself succeeded
        console.print(f"[yellow]logged in, but could not persist to "
                      f"aisha.toml: {exc}[/]")
    console.print(Panel(
        f"[green]✓[/] logged in to [cyan]{res['url']}[/] as "
        f"[bold]{res.get('user', username)}[/]\n"
        f"[dim]url + username saved to aisha.toml [{table}]; password kept "
        f"in the 0600 session file under data_dir only "
        f"(override with HERMES_ADMIN_PASSWORD env)[/]",
        title=f"{name} remote admin", border_style="green"))
    return 0


async def _backbone_logout_async(app: App, args) -> int:
    from .core.toml_edit import delete_toml_key

    name = (args.name or "hermes").strip().lower()
    router = app.router()
    bb = router.backbones.get(name)
    if bb is None or not hasattr(bb, "remote_logout"):
        console.print(f"[red]backbone '{name}' has no remote admin login[/]")
        return 1
    await bb.remote_logout()
    table = f"backbones.{name}.options"
    toml_path = app.config.root / "aisha.toml"
    removed = []
    for key in ("admin_url", "admin_ip", "admin_port", "admin_username",
                "admin_password", "admin_provider"):
        if delete_toml_key(toml_path, table, key):
            removed.append(key)
    bcfg = (app.config.backbones or {}).get(name)
    if bcfg is not None:
        for key in ("admin_url", "admin_ip", "admin_port", "admin_username",
                    "admin_password", "admin_provider"):
            (bcfg.options or {}).pop(key, None)
        app._router = None
    console.print(f"[green]✓[/] logged out of {name} remote admin"
                  + (f" (removed {', '.join(removed)} from aisha.toml)"
                     if removed else ""))
    return 0


async def _backbone_test_async(app: App, args) -> int:
    router = app.router()
    names = args.names or list(router.backbones)
    table = Table(title="Backbone health", header_style="bold cyan")
    table.add_column("backbone")
    table.add_column("ok")
    table.add_column("version")
    table.add_column("detail")
    ok_any = False
    for name in names:
        bb = router.backbones.get(name)
        if bb is None:
            table.add_row(name, "[red]?[/]", "", "unknown backbone")
            continue
        health = await bb.health()
        ok_any = ok_any or health.ok
        table.add_row(
            name,
            "[green]ok[/]" if health.ok else "[red]down[/]",
            health.version, health.detail[:60])
    console.print(table)
    if not args.names:
        await router.aclose_all()
    return 0 if ok_any else 1


# -- memory / search / doctor ------------------------------------------------


def cmd_memory(app: App, args) -> int:
    if args.action == "add":
        content = args.text or sys.stdin.read()
        if args.shared:
            path = app.memory.write_shared(args.name, content)
        else:
            if not args.bot:
                console.print("[red]--bot required unless --shared[/]")
                return 1
            path = app.memory.write_bot(args.bot.lstrip("@"), args.name, content)
        console.print(f"[green]wrote[/] {path}")
        return 0
    if args.action == "show":
        if args.bot:
            text = app.memory.combined_text(args.bot.lstrip("@"))
            title = f"memory · @{args.bot.lstrip('@')} + shared"
        else:
            text = app.memory.shared_text()
            title = "shared memory (read-only for bots)"
        console.print(Panel(text or "(empty)", title=title))
        return 0
    if args.action == "vector":
        return _cmd_vector(app, args)
    return 1


def _cmd_vector(app: App, args) -> int:
    """`aisha memory vector status|install|sync|search|clear` (ChromaDB RAG)."""
    from .core.harness_sync import sync_all
    from .core.vector_memory import (
        VectorMemory, chroma_status, install_status, start_install)

    vact = getattr(args, "vaction", "status") or "status"
    installed, version = chroma_status()

    if vact == "install":
        if installed:
            console.print(f"[green]✓[/] chromadb {version} already installed")
            return 0
        status = start_install(app.config)
        log = app.config.data_dir / "chroma-install.log"
        console.print(f"[yellow]·[/] installing chromadb in background "
                      f"(state: {status['state']})\n  log: {log}")
        return 0

    if not installed:
        console.print("[red]chromadb is not installed[/] — "
                      "run: [cyan]aisha memory vector install[/]")
        return 1

    vm = VectorMemory(app.config)
    if vact == "status":
        st = vm.status()
        console.print(Panel.fit(
            f"chromadb: [green]✓[/] {st.get('version')}\n"
            f"enabled: {'yes' if st.get('enabled') else 'no'}\n"
            f"path: {st.get('path')}\n"
            f"vectors: {st.get('count')}\n"
            f"harnesses: "
            + (", ".join(f"{k}={v}" for k, v in
                         (app.config.harness or {}).items()) or "none"),
            title="vector memory", border_style="blue"))
        return 0
    if vact == "sync":
        res = sync_all(vm, app.config, tuple(app.manager.bots))
        console.print(f"[green]✓[/] ingested {res['added']} file(s) "
                      f"({res['skipped']} skipped) → {res['total']} vectors")
        for s in res["sources"]:
            console.print(f"  [dim]source: {s}[/]")
        for e in res["errors"]:
            console.print(f"  [yellow]! {e}[/]")
        return 0
    if vact == "search":
        query = (args.query or "").strip()
        if not query:
            console.print("[red]query required[/]")
            return 1
        hits = vm.search(query, k=getattr(args, "top", 5))
        if not hits:
            console.print("[dim]no results[/]")
            return 0
        for h in hits:
            console.print(f"[cyan]{h['score']:.0%}[/] [dim]{h['source']}[/] "
                          f"{h['text'][:200]}")
        return 0
    if vact == "clear":
        ok = vm.clear()
        console.print("[green]✓[/] vector store cleared" if ok
                      else "[red]failed to clear[/]")
        return 0 if ok else 1
    console.print(f"[red]unknown vector action '{vact}'[/]")
    return 1


def cmd_search(app: App, args) -> int:
    rows = app.db.search(args.query, bot=(args.bot or None) or None,
                         limit=args.limit)
    if not rows:
        console.print("[dim]no results[/]")
        return 0
    for r in rows:
        console.print(f"[dim]{r['created_at']} {r['role']}[/] "
                      f"{r['content'][:200]}")
    return 0


def cmd_doctor(app: App, args) -> int:
    console.print(Panel.fit(
        f"[bold]AISHA doctor[/] v{__version__}\n"
        f"python: {sys.version.split()[0]}\n"
        f"root: {app.config.root}\n"
        f"home: {app.config.home}\n"
        f"data: {app.config.data_dir}\n"
        f"default model: [cyan]{app.config.default_provider}:"
        f"{app.config.default_model}[/]\n"
        f"bots: {len(app.manager.bots)} · "
        f"skills: {len([s for s in app.skills.scan() if not s.draft])} · "
        f"tools: {len(app.tools.all())}\n"
        f"approval: {app.config.approval.mode}",
        border_style="blue"))

    keys = [p for p in app.providers.enabled() if p.key_present]
    console.print(f"[green]✓[/] {len(keys)} provider keys configured"
                  + (f": {', '.join(p.id for p in keys)}" if keys else ""))
    if not keys:
        console.print("[yellow]! no provider API keys — set NVIDIA_API_KEY "
                      "(free at build.nvidia.com) for the default model[/]")
    if app.manager.bots:
        console.print(f"[green]✓[/] bots: "
                      f"{', '.join('@' + b for b in app.manager.bots)}")
    from .backbones.opencode_v2 import OpenCodeBackbone
    import shutil as _shutil
    oc = _shutil.which("opencode")
    console.print(f"[{'green' if oc else 'yellow'}]"
                  f"{'✓' if oc else '!'}[/] opencode cli: {oc or 'not on PATH'}")
    import shutil
    console.print(f"[{'green' if shutil.which('hermes') else 'yellow'}]"
                  f"{'✓' if shutil.which('hermes') else '!'}[/] hermes cli: "
                  f"{shutil.which('hermes') or 'not on PATH (optional)'}")
    return 0


# ---------------------------------------------------------------------------
# desktop client (serve / desktop)
# ---------------------------------------------------------------------------


def _lan_urls(port: int) -> list[str]:
    """All reachable non-loopback URLs for this machine (Tailscale + LAN)."""
    import socket

    from .auth import lan_ip, tailscale_ip

    ips: list[str] = []
    tip = tailscale_ip()          # Tailscale first — reachable cross-network
    if tip:
        ips.append(tip)
    lip = lan_ip()
    if lip and lip not in ips:
        ips.append(lip)
    try:
        for ai in socket.getaddrinfo(socket.gethostname(), None,
                                     socket.AF_INET):
            ip = ai[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    return [f"http://{ip}:{port}" for ip in ips]


def cmd_serve(app: App, args) -> int:
    """Run the AISHA desktop client: local API + animated web UI."""
    from .webui import WebUIServer, open_window

    # CLI flags beat [webui] in aisha.toml, which beats the defaults.
    lan = bool(getattr(args, "lan", False)) or bool(app.config.webui_lan)
    if lan:
        host = "0.0.0.0"
    else:
        host = (getattr(args, "host", None) or app.config.webui_host
                or "127.0.0.1")
    port = int(getattr(args, "port", None) or app.config.webui_port or 8756)
    require_auth = lan or host not in ("127.0.0.1", "localhost")

    # Discover local models (Ollama etc.) so the model picker shows what is
    # really installed — not just the static catalog guesses.
    try:
        found = app.providers.discover_local(timeout=3.0)
        for pid, info in found.items():
            if info.get("running"):
                console.print(
                    f"[green]✓[/] {pid}: {info['count']} local model(s) discovered"
                    + ("" if not info.get("error") else f" [dim]{info['error']}[/]"))
            else:
                console.print(
                    f"[yellow]![/] {pid} not running"
                    f" [dim]{info.get('error','')}[/]")
    except Exception as exc:  # noqa: BLE001
        console.print(f"[yellow]![/] local model discovery failed: {exc}")

    server = WebUIServer(app, host=host, port=port,
                         require_auth=require_auth)
    url = server.start()
    desktop = bool(getattr(args, "desktop", False))
    mode = "desktop window" if desktop else "browser"
    lan_urls = _lan_urls(port) if host in ("0.0.0.0", "::") else []
    panel = (f"[bold]AISHA desktop client[/] v{__version__}\n"
             f"[bright_cyan]{url}[/]\n"
             f"mode: {mode}\n"
             f"root: {app.config.root}\n"
             f"default model: [cyan]{app.config.default_provider}:"
             f"{app.config.default_model}[/]")
    if lan_urls:
        panel += "\n\n[bold]reachable on this machine:[/]\n" + "\n".join(
            f"  [green]{u}[/]" for u in lan_urls)
    console.print(Panel.fit(panel, title="serve", border_style="blue"))
    if require_auth:
        code = server.tokens.mint_pair()
        console.print(Panel.fit(
            f"[bold]Multi-device mode[/] — device pairing required\n"
            f"open this link on another device:\n"
            f"[green]{server.pair_url(code)}[/]\n\n"
            f"[dim]valid 5 min · single use · run `aisha pair` for a fresh link[/]",
            title="pair", border_style="green"))
    if not args.no_open:
        if open_window(url, app_mode=desktop):
            console.print(f"[green]✓[/] window opened ({mode})")
        else:
            console.print(f"[yellow]![/] open {url} manually")
    console.print("[dim]press ctrl-c to stop[/]")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("\n[dim]server stopped[/]")
    finally:
        server.stop()
    return 0


def cmd_pair(app: App, args) -> int:
    """Mint a one-time pairing link for the running server."""
    import json
    import urllib.error
    import urllib.request

    port = getattr(args, "port", None) or 8756
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/pair", method="POST",
        data=b"{}", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        console.print("[red]✗[/] no AISHA server on 127.0.0.1:"
                      f"{port} — start one with [cyan]aisha serve --lan[/]")
        return 1
    console.print(Panel.fit(
        f"[bold]Pair this device[/]\n"
        f"[green]{data['url']}[/]\n\n"
        f"open the link on the phone/PC (browser or AISHA app)\n"
        f"[dim]valid {int(data.get('expires_in', 300))}s · single use[/]",
        title="pair", border_style="green"))
    return 0


def cmd_rollback(app: App, args) -> int:
    """List checkpoints, or restore one by id."""
    _cmd_rollback(app, getattr(args, "id", "") or "")
    return 0


def cmd_git(app: App, args) -> int:
    """Git workflow: inspect state, stage+commit, push, open PR."""
    from rich.console import Console
    from rich.panel import Panel

    from .core.observability import (
        GitBlockedError, assert_git_allowed, inspect_git_state,
        open_or_update_pr, rollback_checkpoint, stage_and_commit,
    )
    from .core.gates import GateVerdict, evaluate_permission_policy, mint_override_token

    sub = getattr(args, "git_sub", "status")
    root = app.config.root
    override = mint_override_token("git_commit")

    if sub == "status":
        st = inspect_git_state(root)
        console = Console()
        console.print(Panel.fit(
            f"repo: {'yes' if st.is_repo else 'no'}\n"
            f"branch: {st.branch or '-'}\n"
            f"clean: {st.clean}\n"
            f"modified: {', '.join(st.modified) or '-'}\n"
            f"staged: {', '.join(st.staged) or '-'}\n"
            f"untracked: {', '.join(st.untracked) or '-'}\n"
            f"HEAD: {st.head_sha or '-'}\n"
            f"{st.status_summary}",
            title="git state", border_style="blue"))
        return 0

    if sub == "commit":
        message = getattr(args, "message", None) or "chore: aisha commit"
        files = tuple(getattr(args, "files", []) or [])
        decision = evaluate_permission_policy(
            "git_commit", risk_tier="critical", mode="interactive",
            files=files, override_token=override)
        if not decision.allowed:
            console = Console()
            console.print(f"[red]✗[/] {decision.reason}")
            return 1
        try:
            assert_git_allowed(GateVerdict(passed=True),
                               action="git_commit",
                               override_token=override)
            result = stage_and_commit(files, message, cwd=root,
                                      gate_verdict=GateVerdict(passed=True),
                                      require_gate=False)
        except GitBlockedError as exc:
            console = Console()
            console.print(f"[red]✗[/] {exc}")
            return 1
        if result["ok"]:
            console.print(f"[green]✓[/] committed {result['commit_sha'][:8]}")
            return 0
        console.print(f"[red]✗[/] {result['detail']}")
        return 1

    if sub == "push":
        import subprocess
        proc = subprocess.run(["git", "push"], cwd=str(root),
                              capture_output=True, text=True)
        if proc.returncode == 0:
            console = Console()
            console.print(f"[green]✓[/] pushed")
            return 0
        console.print(f"[red]✗[/] {proc.stderr.strip()}")
        return 1

    if sub == "pr":
        title = getattr(args, "title", None) or "chore: aisha changes"
        body = getattr(args, "body", None) or "Auto-generated by AISHA."
        base = getattr(args, "base", None) or "main"
        try:
            result = open_or_update_pr(title, body, base=base, cwd=root,
                                       gate_verdict=GateVerdict(passed=True),
                                       require_gate=False)
        except GitBlockedError as exc:
            console = Console()
            console.print(f"[red]✗[/] {exc}")
            return 1
        if result["ok"]:
            console.print(f"[green]✓[/] PR: {result['pr_url']}")
            return 0
        console.print(f"[red]✗[/] {result['detail']}")
        return 1

    if sub == "rollback":
        cp_id = getattr(args, "id", "") or ""
        try:
            result = rollback_checkpoint(cp_id, cwd=root,
                                         gate_verdict=GateVerdict(passed=True),
                                         require_gate=False)
        except GitBlockedError as exc:
            console = Console()
            console.print(f"[red]✗[/] {exc}")
            return 1
        if result["ok"]:
            console.print(f"[green]✓[/] {result['detail']}")
            return 0
        console.print(f"[red]✗[/] {result['detail']}")
        return 1

    console = Console()
    console.print("Usage: aisha git <status|commit|push|pr|rollback>")
    return 1


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aisha",
        description="AISHA — Autonomous Intelligent Super Human Assistant")
    p.add_argument("--version", action="version", version=f"aisha {__version__}")
    p.add_argument("--root", type=Path, default=None,
                   help="project root (default: cwd / nearest aisha.toml)")
    p.add_argument("--yes", "-y", action="store_true",
                   help="auto-approve tool actions")
    sub = p.add_subparsers(dest="cmd")

    c = sub.add_parser("chat", help="interactive chat (default)")
    c.add_argument("--model", "-m")
    c.add_argument("--backbone", "-b", choices=["native", "opencode", "hermes",
                                                "odysseus", "auto"])
    c.add_argument("--bot", help="talk to a bot persona")
    c.set_defaults(func=cmd_chat)

    a = sub.add_parser("ask", help="one-shot prompt")
    a.add_argument("prompt")
    a.add_argument("--model", "-m")
    a.add_argument("--bot")
    a.add_argument("--output", "-o")
    a.set_defaults(func=cmd_ask)

    pr = sub.add_parser("provider", help="provider management")
    pr_sub = pr.add_subparsers(dest="action")
    pr_sub.add_parser("list")
    pt = pr_sub.add_parser("test")
    pt.add_argument("providers", nargs="*")
    pt.add_argument("--free", action="store_true", help="only free-tier")
    pr_sub.add_parser("discover", help="scan local runtimes (Ollama) for models")
    pr.set_defaults(func=cmd_provider, action="list")

    mo = sub.add_parser("model", help="model catalog")
    mo_sub = mo.add_subparsers(dest="action")
    ml = mo_sub.add_parser("list")
    ml.add_argument("--provider")
    ml.add_argument("--free", action="store_true")
    ml.add_argument("--local", action="store_true",
                    help="only models discovered on a local runtime")
    ms = mo_sub.add_parser("set")
    ms.add_argument("ref", help="provider:model")
    mo.set_defaults(func=cmd_model, action="list")

    sk = sub.add_parser("skill", help="skill management")
    sk_sub = sk.add_subparsers(dest="action")
    sk_sub.add_parser("list")
    ss = sk_sub.add_parser("show")
    ss.add_argument("id")
    sa = sk_sub.add_parser("approve")
    sa.add_argument("id")
    sr = sk_sub.add_parser("reject")
    sr.add_argument("id")
    sk.set_defaults(func=cmd_skill, action="list")

    bt = sub.add_parser("bot", help="bot management")
    bt_sub = bt.add_subparsers(dest="action")
    bt_sub.add_parser("list")
    bs = bt_sub.add_parser("show")
    bs.add_argument("name")
    bk = bt_sub.add_parser("talk")
    bk.add_argument("name")
    bd = bt_sub.add_parser("send")
    bd.add_argument("name")
    bd.add_argument("message")
    bt.set_defaults(func=cmd_bot, action="list")

    cr = sub.add_parser("cron", help="scheduled agent jobs")
    cr_sub = cr.add_subparsers(dest="action")
    ca = cr_sub.add_parser("add")
    ca.add_argument("schedule")
    ca.add_argument("prompt")
    ca.add_argument("--bot")
    ca.add_argument("--deliver")
    cr_sub.add_parser("list")
    crx = cr_sub.add_parser("remove")
    crx.add_argument("id")
    crun = cr_sub.add_parser("run", help="run the scheduler in foreground")
    crun.add_argument("--interval", type=float, default=20.0)
    cr.set_defaults(func=cmd_cron, action="list")

    tk = sub.add_parser("tasks", help="delegation tasks")
    tk.add_argument("--status")
    tk.set_defaults(func=cmd_tasks)

    bb = sub.add_parser("backbones", help="external harness backbones")
    bb_sub = bb.add_subparsers(dest="action")
    bb_sub.add_parser("list")
    bt2 = bb_sub.add_parser("test")
    bt2.add_argument("names", nargs="*")
    bl = bb_sub.add_parser("login", help="log in to a backbone's remote admin "
                           "endpoint (hermes: dashboard on admin IP :9119 "
                           "with username/password)")
    bl.add_argument("name", nargs="?", default="hermes")
    bl.add_argument("--url", default=None,
                    help="full admin URL, e.g. http://100.72.70.77:9119")
    bl.add_argument("--ip", default=None, help="admin IP/host (with --port)")
    bl.add_argument("--port", type=int, default=9119,
                    help="admin dashboard port (default 9119)")
    bl.add_argument("-u", "--username", default=None)
    bl.add_argument("-p", "--password", default=None,
                    help="omit to read HERMES_ADMIN_PASSWORD or prompt")
    bo = bb_sub.add_parser("logout", help="log out of the remote admin session "
                           "and clear saved admin_* options")
    bo.add_argument("name", nargs="?", default="hermes")
    bb.set_defaults(func=cmd_backbones, action="list")

    me = sub.add_parser("memory", help="memory management")
    me_sub = me.add_subparsers(dest="action")
    ma = me_sub.add_parser("add")
    ma.add_argument("name")
    ma.add_argument("--bot")
    ma.add_argument("--shared", action="store_true")
    ma.add_argument("--text", default=None)
    msh = me_sub.add_parser("show")
    msh.add_argument("--bot")
    mvec = me_sub.add_parser("vector", help="ChromaDB vector memory (RAG)")
    mvec.add_argument("vaction",
                      choices=["status", "install", "sync", "search", "clear"],
                      nargs="?", default="status")
    mvec.add_argument("query", nargs="?", default=None)
    mvec.add_argument("-k", "--top", type=int, default=5)
    me.set_defaults(func=cmd_memory, action="show")

    se = sub.add_parser("search", help="FTS search over session history")
    se.add_argument("query")
    se.add_argument("--bot")
    se.add_argument("--limit", type=int, default=20)
    se.set_defaults(func=cmd_search)

    doc = sub.add_parser("doctor", help="diagnose the installation")
    doc.set_defaults(func=cmd_doctor)

    sv = sub.add_parser("serve", help="run the desktop client (web UI + API)")
    sv.add_argument("--port", type=int, default=None,
                    help="default: [webui] port, else 8756")
    sv.add_argument("--host", default=None,
                    help="default: [webui] host, else 127.0.0.1 "
                         "(loopback only — no auth on the API)")
    sv.add_argument("--lan", action="store_true",
                    help="listen on all interfaces (device pairing required); "
                         "same as [webui] lan = true")
    sv.add_argument("--no-open", action="store_true",
                    help="don't auto-open the browser")
    sv.set_defaults(func=cmd_serve, desktop=False)

    dk = sub.add_parser("desktop", help="open the client in a desktop app window")
    dk.add_argument("--port", type=int, default=None)
    dk.add_argument("--host", default=None)
    dk.add_argument("--lan", action="store_true",
                    help="listen on all interfaces (device pairing required)")
    dk.add_argument("--no-open", action="store_true")
    dk.set_defaults(func=cmd_serve, desktop=True)

    pa = sub.add_parser("pair",
                        help="mint a one-time pairing link for the running server")
    pa.add_argument("--port", type=int, default=8756)
    pa.set_defaults(func=cmd_pair)

    rb = sub.add_parser("rollback",
                        help="list or restore file-change checkpoints")
    rb.add_argument("id", nargs="?", default="",
                    help="checkpoint id (omit to list)")
    rb.set_defaults(func=cmd_rollback)

    gt = sub.add_parser("git", help="git workflow: status/commit/push/pr/rollback")
    gt.add_argument("git_sub", nargs="?", default="status",
                    help="status | commit | push | pr | rollback")
    gt.add_argument("-m", "--message", default=None,
                    help="commit message")
    gt.add_argument("-f", "--files", nargs="*", default=None,
                    help="files to commit")
    gt.add_argument("-t", "--title", default=None,
                    help="PR title")
    gt.add_argument("-b", "--body", default=None,
                    help="PR body")
    gt.add_argument("--base", default="main",
                    help="PR base branch")
    gt.add_argument("--id", default="",
                    help="checkpoint id (for rollback)")
    gt.set_defaults(func=cmd_git)

    ch = sub.add_parser("chat-alias", help=argparse.SUPPRESS)
    ch.set_defaults(func=cmd_chat)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    # bare `aisha` or `aisha <prompt>` → chat/ask convenience
    known = {"chat", "ask", "provider", "model", "skill", "bot", "cron",
             "tasks", "backbones", "memory", "search", "doctor", "serve",
             "desktop", "pair", "rollback", "git", "-h", "--help",
             "--version"}
    if not argv or (argv[0] not in known and not argv[0].startswith("-")):
        if argv and argv[0] not in known:
            args = parser.parse_args(["ask", *argv])
        else:
            args = parser.parse_args(["chat"])
    else:
        args = parser.parse_args(argv)

    try:
        app = App(root=args.root, yes=getattr(args, "yes", False))
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]failed to start:[/] {type(exc).__name__}: {exc}")
        return 1

    try:
        return int(args.func(app, args) or 0)
    except KeyboardInterrupt:
        console.print("\n[dim]interrupted[/]")
        return 130
    finally:
        asyncio.run(_shutdown(app))


async def _shutdown(app: App) -> None:
    try:
        if app._router is not None:
            await app._router.aclose_all()
    except Exception:  # noqa: BLE001
        pass
    try:
        await app.llm.aclose()
    except Exception:  # noqa: BLE001
        pass
    app.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
