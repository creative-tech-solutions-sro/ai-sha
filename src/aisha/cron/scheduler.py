"""Cron scheduler — natural-language/cron agent jobs bound to bots.

Schedule formats:
  * "every N minutes"
  * "every N hours"
  * 5-field cron:  minute hour dom month dow   (supports *, */n, a-b, lists)
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from ..config import AishaConfig

_DELIVER_LIMIT = 20_000
ResultCB = Callable[[dict, str], Awaitable[None]]

_EVERY_RE = re.compile(r"^every\s+(\d+)\s+(minute|minutes|hour|hours)$",
                       re.I)


def next_run(schedule: str, now: datetime | None = None) -> datetime | None:
    """Compute the next fire time for a schedule, or None if unparsable."""
    now = now or datetime.now()
    s = schedule.strip()

    m = _EVERY_RE.match(s)
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        delta = timedelta(minutes=n) if unit.startswith("minute") \
            else timedelta(hours=n)
        if n <= 0:
            return None
        return now + delta

    fields = s.split()
    if len(fields) != 5:
        return None

    try:
        spec = [_parse_field(f, i) for i, f in enumerate(fields)]
    except ValueError:
        return None
    minute_f, hour_f, dom_f, month_f, dow_f = spec

    # iterate minute-by-minute, bounded to ~45 days
    t = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    horizon = t + timedelta(days=45)
    while t <= horizon:
        if (t.month in month_f and t.day in dom_f
                and _dow(t, fields) in dow_f
                and t.hour in hour_f and t.minute in minute_f):
            return t
        t += timedelta(minutes=1)
    return None


def _dow(t: datetime, raw_fields: list[str]) -> int:
    # cron dow: 0-6 (0=Sunday); python weekday(): Monday=0
    py = t.weekday()
    cron = (py + 1) % 7
    # also accept 7 as Sunday
    if raw_fields[4] == "7" and cron == 0:
        return 7
    return cron


def _parse_field(field: str, idx: int) -> set[int]:
    ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)][idx]
    lo, hi = ranges
    out: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        step = 1
        if "/" in part:
            part, _, step_s = part.partition("/")
            step = int(step_s)
            if step <= 0:
                raise ValueError("bad step")
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            start, end = int(a), int(b)
        else:
            start = end = int(part)
            if idx in (3, 5) and "/" in field and part == "*":
                pass
        if start < lo or end > hi or start > end:
            raise ValueError(f"out of range: {field}")
        out.update(range(start, end + 1, step))
    if not out:
        raise ValueError(f"empty field: {field}")
    return out


class Scheduler:
    """Runs due cron jobs as bot turns."""

    def __init__(self, config: AishaConfig, db: Any, manager: Any):
        self.config = config
        self.db = db
        self.manager = manager
        self.on_result: ResultCB | None = None   # delivery hook (CLI/web)
        self._task: asyncio.Task | None = None
        self._running_jobs: set[str] = set()

    # ------------------------------------------------------------------
    def add(self, bot: str, schedule: str, prompt: str,
            deliver_to: str = "cli", model: str = "") -> dict:
        nxt = next_run(schedule)
        if nxt is None and not _EVERY_RE.match(schedule.strip()):
            raise ValueError(
                f"cannot parse schedule '{schedule}' (use 'every N minutes', "
                f"'every N hours', or 5-field cron like '0 7 * * 1-5')")
        jid = self.db.add_job(bot=bot, schedule=schedule, prompt=prompt,
                              deliver_to=deliver_to or "cli",
                              next_run=nxt.isoformat(timespec="minutes") if nxt else None,
                              model=model or "")
        return self.get(jid)

    def set_model(self, job_id: str, model: str) -> dict:
        """Set the model-routing spec for a job.

        The stored value is one of:

        ``""``                 → auto: pick by the task-size heuristic
        ``"small"/"medium"/"large"`` → force that size tier
        ``"provider:model"``  → manual pin (always wins)
        """
        self.db.set_job_model(job_id, (model or "").strip())
        return self.get(job_id)

    def resolve_model(self, job: dict) -> str:
        """Resolve the model a job should use.

        Priority: a manually pinned model → a forced size tier → auto
        routing by the task-size heuristic.
        """
        from ..core.model_router import SIZES, pick_model
        spec = (job.get("model") or "").strip()
        if spec and spec not in SIZES:
            return spec                      # manual pin wins
        available = []
        try:
            for p, m in self.manager.providers.list_models():
                available.append(f"{p.id}:{m.id}")
        except Exception:  # noqa: BLE001
            available = []
        mode = spec if spec in SIZES else "auto"
        return pick_model(job.get("prompt", ""), mode=mode,
                          manual="", available=available)

    def get(self, job_id: str) -> dict:
        for j in self.db.list_jobs():
            if j["id"] == job_id:
                return j
        raise KeyError(job_id)

    def jobs(self) -> list[dict]:
        return self.db.list_jobs()

    def remove(self, job_id: str) -> bool:
        before = len(self.db.list_jobs())
        self.db.delete_job(job_id)
        return len(self.db.list_jobs()) < before

    # ------------------------------------------------------------------
    async def tick(self, now: datetime | None = None) -> list[dict]:
        """Run all due jobs once. Returns the jobs that ran."""
        now = now or datetime.now()
        ran: list[dict] = []
        for job in self.db.due_jobs(now.isoformat(timespec="seconds")):
            if job["id"] in self._running_jobs:
                continue
            self._running_jobs.add(job["id"])
            try:
                text = await self.run_job(job)
                ran.append({**job, "output": text})
            finally:
                self._running_jobs.discard(job["id"])
            nxt = next_run(job["schedule"], now)
            self.db.mark_job(job["id"],
                             nxt.isoformat(timespec="minutes") if nxt else None,
                             last_run=now.isoformat(timespec="seconds"))
        return ran

    async def run_job(self, job: dict) -> str:
        thread = f"cron:{job['id']}"
        model_ref = self.resolve_model(job)
        try:
            text, err = await self.manager._collect(  # noqa: SLF001 — internal API
                job["bot"], job["prompt"], thread=thread, interactive=False,
                model_ref=model_ref or None)
        except TypeError:
            # older manager signature without model_ref
            text, err = await self.manager._collect(  # noqa: SLF001
                job["bot"], job["prompt"], thread=thread, interactive=False)
        if err and not text:
            text = f"[cron job error] {err}"
        text = text[:_DELIVER_LIMIT]
        try:
            self.db.mark_job_result(job["id"], "failed" if err else "ok",
                                    text[:2000])
        except Exception:  # noqa: BLE001
            pass
        if self.on_result:
            await self.on_result(job, text)
        return text

    # ------------------------------------------------------------------
    async def run_forever(self, interval: float = 20.0) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — keep scheduler alive
                print(f"[cron] tick error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(interval)

    def start(self) -> asyncio.Task:
        if self._task and not self._task.done():
            return self._task
        self._task = asyncio.create_task(self.run_forever())
        return self._task

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
