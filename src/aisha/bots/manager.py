"""BotManager — loads bots, runs persona turns, routes messages, delegates.

Key flows:
  run_turn       user/CLI → bot persona turn (events streamed)
  send_message   bot → bot chat (allow_from enforced, shared peer thread)
  delegate       structured task handoff with task DAG + hop limits
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from ..config import AishaConfig
from ..core.events import ErrorEvent, Event, RunFinished, StatusEvent, TextDelta
from ..core.loop import AgentLoop
from ..core.prompt import PromptBuilder, PromptContext, load_context_file
from ..skills.loader import SkillRegistry
from .bus import BotBus, Envelope
from .manifest import BotConfig, load_bots
from .memory import MemoryManager

EmitCB = Callable[[Event], Awaitable[None]]
ApproveCB = Callable[[str, dict], Awaitable[bool]]

_RESULT_LIMIT = 20_000


class BotError(RuntimeError):
    pass


class BotManager:
    def __init__(
        self,
        config: AishaConfig,
        db: Any,
        loop: AgentLoop,
        skills: SkillRegistry,
        memory: MemoryManager,
        bus: BotBus | None = None,
        prompt_builder: PromptBuilder | None = None,
    ):
        self.config = config
        self.db = db
        self.loop = loop
        self.skills = skills
        self.memory = memory
        self.bus = bus or BotBus()
        self.prompt_builder = prompt_builder or PromptBuilder()
        self.bots: dict[str, BotConfig] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        # set by the harness (CLI) once the scheduler exists, so bots can
        # schedule cron jobs from inside a turn
        self.cron: Any = None

    # ------------------------------------------------------------------
    def load(self) -> dict[str, BotConfig]:
        bots_dir = self.config.resolve(self.config.bots_dir)
        self.bots = load_bots(bots_dir)
        for name in self.bots:
            self.bus.register(name)
        return self.bots

    def get(self, name: str) -> BotConfig:
        key = name.strip().lstrip("@")
        try:
            return self.bots[key]
        except KeyError:
            known = ", ".join(sorted(self.bots)) or "(none)"
            raise BotError(f"unknown bot '@{key}' — loaded: {known}") from None

    def exists(self, name: str) -> bool:
        return name.strip().lstrip("@") in self.bots

    def available(self, exclude: str = "") -> list[dict[str, Any]]:
        out = []
        exc = exclude.lstrip("@")
        for name, b in self.bots.items():
            if name == exc:
                continue
            out.append({
                "name": name,
                "display": b.display,
                "description": b.description,
                "model": b.model_ref or "default",
                "skills": [sid for sid, _ in
                           self.skills.index_for_bot(name, b.skills)],
            })
        return out

    # ------------------------------------------------------------------
    def system_for(self, bot: BotConfig) -> str:
        # A globally configured master prompt overrides the bot's SOUL.md
        # identity (see Settings → Master Prompt).
        master = (self.config.master_prompt or "").strip() or bot.master_prompt
        ctx = PromptContext(
            master_prompt=master,
            skill_index=self.skills.index_for_bot(bot.name, bot.skills),
            context_text=load_context_file(self.config.root),
            memory_text=self.memory.combined_text(bot.name),
            bot_name=bot.display,
        )
        return self.prompt_builder.build(ctx)

    def _tool_ctx(self, bot: BotConfig | None, thread: str, hops: int,
                  emit: EmitCB | None, approve: ApproveCB | None,
                  interactive: bool, cron: Any = None):
        from ..hooks import tool_extras
        from ..tools.registry import ToolContext
        return ToolContext(
            config=self.config,
            cwd=self.config.root,
            bot=bot.name if bot else "",
            interactive=interactive,
            approve=approve,
            emit=emit,
            db=self.db,
            manager=self,
            cron=cron,
            skills=self.skills,
            extra={"thread_id": thread, "hops": hops,
                   **tool_extras(self.config.root)},
        )

    # ------------------------------------------------------------------
    def _candidates(self, bot: BotConfig | None) -> list[str]:
        """Model refs to try, pre-filtered for resolvable + keyed providers."""
        refs: list[str] = []
        if bot:
            if bot.model_ref:
                refs.append(bot.model_ref)
            refs.extend(bot.fallback)
        refs.append(f"{self.config.default_provider}:{self.config.default_model}")
        out: list[str] = []
        seen: set[str] = set()
        for ref in refs:
            if ref in seen:
                continue
            seen.add(ref)
            try:
                resolved = self.loop.providers.resolve(ref)
            except Exception:  # noqa: BLE001
                continue
            if resolved.api_key or resolved.provider.local:
                out.append(resolved.ref)
        return out

    async def run_turn(
        self,
        bot_name: str,
        user_input: str,
        *,
        thread: str = "dm",
        emit: EmitCB | None = None,
        approve: ApproveCB | None = None,
        allowed: list[str] | None = None,
        denied: list[str] | None = None,
        interactive: bool = True,
        delegation_hops: int = 1,
        model_ref: str | None = None,
        persist: bool = True,
        session_id: str | None = None,
    ) -> AsyncIterator[Event]:
        """Run one persona turn for a bot; yields events."""
        bot = self.get(bot_name)
        session_id = session_id or self.db.get_or_create_session(bot.name, thread)
        system = self.system_for(bot)
        tool_ctx = self._tool_ctx(bot, thread, delegation_hops, emit, approve,
                                  interactive, cron=self.cron)

        allow = allowed if allowed is not None else bot.tools_allow
        deny = denied if denied is not None else bot.tools_deny

        candidates = [model_ref] if model_ref else self._candidates(bot)
        if not candidates:
            yield ErrorEvent(f"@{bot.name}: no usable model (missing API keys?)")
            yield RunFinished(reason="error", session_id=session_id)
            return

        last_error: str = ""
        for ref in candidates:
            failed = False
            async for ev in self.loop.run(
                session_id=session_id,
                user_input=user_input,
                system=system,
                model_ref=ref,
                tool_ctx=tool_ctx,
                allowed=allow,
                denied=deny,
                backbone="native",
                bot=bot.name,
                persist=persist,
            ):
                if isinstance(ev, ErrorEvent):
                    failed = True
                    last_error = ev.message
                yield ev
            if not failed:
                return
            if ref != candidates[-1]:
                yield StatusEvent(f"@{bot.name}: {ref} failed ({last_error[:120]}) — trying fallback")
                continue
            return

    # ------------------------------------------------------------------
    async def _collect(
        self,
        bot_name: str,
        user_input: str,
        *,
        thread: str,
        emit: EmitCB | None = None,
        approve: ApproveCB | None = None,
        interactive: bool = True,
        delegation_hops: int = 1,
        forward_events: bool = False,
        model_ref: str | None = None,
    ) -> tuple[str, str]:
        """Run a turn collecting final text. Returns (text, error)."""
        parts: list[str] = []
        error = ""
        async for ev in self.run_turn(
            bot_name, user_input, thread=thread, emit=emit, approve=approve,
            interactive=interactive, delegation_hops=delegation_hops,
            model_ref=model_ref,
        ):
            if isinstance(ev, TextDelta):
                parts.append(ev.text)
            elif isinstance(ev, ErrorEvent):
                error = ev.message
            if forward_events and emit is not None and not isinstance(ev, TextDelta):
                await emit(ev)
        text = "".join(parts).strip()
        if error and not text:
            text = f"[{bot_name} error] {error}"
        return text[:_RESULT_LIMIT], error

    # ------------------------------------------------------------------
    def _check_access(self, target: BotConfig, from_bot: str, kind: str) -> str | None:
        if not target.allow_delegation and kind == "delegate":
            return f"@{target.name} does not accept delegations"
        if target.allow_from and from_bot.lstrip("@") not in target.allow_from \
                and from_bot.lstrip("@") != target.name:
            return (f"@{target.name} only accepts from: "
                    f"{', '.join(target.allow_from)}")
        return None

    @staticmethod
    def _peer_thread(a: str, b: str) -> str:
        pair = sorted([a.lstrip("@"), b.lstrip("@")])
        return f"peer:{pair[0]}:{pair[1]}"

    # ------------------------------------------------------------------
    async def send_message(self, *, from_bot: str, to: str, text: str,
                           thread_id: str = "") -> str:
        to = to.strip()
        if to.startswith("#"):
            subs = self.bus.channels().get(to, [])
            if not subs:
                return (f"[channel {to} has no active subscribers] "
                        f"use delegate for cross-bot work")
            replies = []
            for sub in subs:
                if sub == from_bot:
                    continue
                reply, _ = await self._collect(
                    sub, f"{from_bot} in {to} says:\n{text}",
                    thread=f"channel:{to}", interactive=False)
                replies.append(f"@{sub}: {reply}")
            self.db.log_bus(from_bot, to, "chat", text, thread_id)
            return "\n\n".join(replies) or f"[channel {to}] nobody else present"

        target = self.get(to)
        denial = self._check_access(target, from_bot, kind="chat")
        if denial:
            return f"[denied] {denial}"

        thread = self._peer_thread(from_bot, target.name)
        self.db.log_bus(from_bot, target.name, "chat", text, thread_id)
        reply, err = await self._collect(
            target.name,
            f"{from_bot} says:\n{text}",
            thread=thread,
            interactive=False,
        )
        self.db.log_bus(target.name, from_bot, "result", reply, thread_id)
        return reply or f"[no reply from @{target.name}] {err}"

    # ------------------------------------------------------------------
    async def delegate(self, *, from_bot: str, to: str, task: str,
                       context: dict | None = None, wait: bool = True,
                       parent_thread: str = "", hops: int = 1) -> str:
        to = to.strip()
        if to.lstrip("@") == from_bot.lstrip("@"):
            return "[denied] a bot cannot delegate to itself"

        target = self.get(to)
        denial = self._check_access(target, from_bot, kind="delegate")
        if denial:
            self._record_denied(from_bot, target.name, task, denial)
            return f"[denied] {denial}"
        if hops + 1 > target.max_hops:
            msg = (f"[denied] delegation chain too deep for @{target.name} "
                   f"(max_hops={target.max_hops}, would be {hops + 1})")
            self._record_denied(from_bot, target.name, task, msg)
            return msg

        task_id = self.db.create_task(
            from_bot=from_bot, to_bot=target.name, prompt=task,
            context=context, thread_id=parent_thread, hops=hops + 1)

        prompt = self._delegation_prompt(from_bot, task, context)

        if wait:
            self.db.update_task(task_id, "running")
            text, err = await self._collect(
                target.name, prompt, thread=f"task:{task_id}",
                interactive=False, delegation_hops=hops + 1)
            status = "done" if not err else "failed"
            self.db.update_task(task_id, status, result=text)
            self.db.log_bus(from_bot, target.name, "delegate", task, task_id)
            self.db.log_bus(target.name, from_bot, "result", text, task_id)
            if err and not text:
                return f"[delegation failed: {err}] (task {task_id})"
            return (f"RESULT from @{target.name} (task {task_id}):\n{text}"
                    if text else f"[empty result from @{target.name}]")

        # async dispatch
        self.db.update_task(task_id, "running")
        self.db.log_bus(from_bot, target.name, "delegate", task, task_id)
        bg = asyncio.create_task(self._background_delegation(
            task_id, target.name, prompt, hops + 1))
        self._bg_tasks.add(bg)
        bg.add_done_callback(self._bg_tasks.discard)
        return (f"Task {task_id} dispatched to @{target.name} (async). "
                f"Track with: aisha tasks")

    def _record_denied(self, from_bot: str, to: str, task: str, why: str) -> None:
        tid = self.db.create_task(from_bot=from_bot, to_bot=to.lstrip("@"),
                                  prompt=task)
        self.db.update_task(tid, "denied", result=why)

    async def _background_delegation(self, task_id: str, bot: str, prompt: str,
                                     hops: int) -> None:
        try:
            text, err = await self._collect(
                bot, prompt, thread=f"task:{task_id}",
                interactive=False, delegation_hops=hops)
            self.db.update_task(task_id, "done" if not err else "failed", result=text)
            self.db.log_bus(bot, "#tasks", "result", text, task_id)
        except Exception as exc:  # noqa: BLE001
            self.db.update_task(task_id, "failed", result=f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _delegation_prompt(from_bot: str, task: str, context: dict | None) -> str:
        parts = [f"Delegated task from @{from_bot}.", "", "TASK:", task.strip()]
        if context:
            parts += ["", "CONTEXT:", json.dumps(context, ensure_ascii=False,
                                                  indent=2)[:4000]]
        parts += ["", "Complete the task using your tools/skills and return the "
                      "deliverable as your final message."]
        return "\n".join(parts)
