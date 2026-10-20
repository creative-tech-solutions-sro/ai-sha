"""In-process bot message bus — envelopes, queues, channel subscriptions."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field


@dataclass
class Envelope:
    sender: str
    target: str                 # "@bot" | "#channel"
    text: str
    kind: str = "chat"          # chat | delegate | result | cron
    thread_id: str = ""
    task_id: str = ""
    hops: int = 1
    meta: dict = field(default_factory=dict)


class BotBus:
    def __init__(self) -> None:
        self._queues: dict[str, asyncio.Queue[Envelope]] = {}
        self._channels: dict[str, set[str]] = {}   # channel -> subscriber bots
        self.history: list[Envelope] = []

    # ------------------------------------------------------------------
    def register(self, name: str) -> asyncio.Queue[Envelope]:
        return self._queues.setdefault(name, asyncio.Queue())

    def unregister(self, name: str) -> None:
        self._queues.pop(name, None)
        for subs in self._channels.values():
            subs.discard(name)

    def subscribe(self, bot: str, channel: str) -> None:
        self._channels.setdefault(channel, set()).add(bot)

    def unsubscribe(self, bot: str, channel: str) -> None:
        self._channels.get(channel, set()).discard(bot)

    def channels(self) -> dict[str, list[str]]:
        return {c: sorted(s) for c, s in self._channels.items()}

    # ------------------------------------------------------------------
    async def put(self, env: Envelope) -> int:
        """Queue an envelope; returns number of recipients."""
        self.history.append(env)
        if env.target.startswith("#"):
            recipients = self._channels.get(env.target, set())
            for bot in recipients:
                self.register(bot).put_nowait(env)
            return len(recipients)
        target = env.target.lstrip("@")
        self.register(target).put_nowait(env)
        return 1

    async def get(self, name: str, timeout: float = 30.0) -> Envelope | None:
        q = self.register(name)
        try:
            return await asyncio.wait_for(q.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    def pending(self, name: str) -> int:
        q = self._queues.get(name)
        return q.qsize() if q else 0
