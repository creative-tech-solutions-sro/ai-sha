"""Cron scheduler: next_run computation for all schedule formats, tick()."""

from __future__ import annotations

from datetime import datetime

from aisha.cron.scheduler import Scheduler, next_run


def test_every_minutes():
    now = datetime(2026, 1, 1, 10, 0, 0)
    nxt = next_run("every 30 minutes", now)
    assert nxt == datetime(2026, 1, 1, 10, 30)


def test_every_hours():
    now = datetime(2026, 1, 1, 10, 0, 0)
    nxt = next_run("every 2 hours", now)
    assert nxt == datetime(2026, 1, 1, 12, 0)


def test_cron_daily_fixed_time():
    # next 07:00 from 10:00 → tomorrow 07:00
    now = datetime(2026, 1, 1, 10, 0, 0)
    nxt = next_run("0 7 * * *", now)
    assert nxt == datetime(2026, 1, 2, 7, 0)


def test_cron_wildcard_minute_steps():
    # every 15 minutes during hour 9 → next such slot after 09:07 is 09:15
    now = datetime(2026, 1, 1, 9, 7, 0)
    nxt = next_run("*/15 9 * * *", now)
    assert nxt == datetime(2026, 1, 1, 9, 15)


def test_cron_dow_weekdays():
    # 2026-01-01 is a Thursday (cron dow=4). "0 7 * * 1-5" next weekday 07:00
    # is the same day if before 07:00, else next weekday.
    now = datetime(2026, 1, 1, 8, 0, 0)   # Thu 08:00
    nxt = next_run("0 7 * * 1-5", now)
    # next weekday 07:00 after Thu 08:00 → Fri 2026-01-02 07:00
    assert nxt == datetime(2026, 1, 2, 7, 0)


def test_cron_lists_and_ranges():
    # minute list 0,30 during hour 12; from 12:45 → next day 12:00
    now = datetime(2026, 1, 1, 12, 45, 0)
    nxt = next_run("0,30 12 * * *", now)
    assert nxt == datetime(2026, 1, 2, 12, 0)


def test_invalid_schedule_returns_none():
    assert next_run("not a schedule") is None
    assert next_run("99 99 * * *") is None        # out of range
    assert next_run("* * *") is None              # wrong field count
    assert next_run("every 0 minutes") is None    # zero interval


def test_scheduled_job_stores_and_runs(cfg):
    """End-to-end: Scheduler.add() computes next_run; tick() runs a due job."""
    from datetime import timedelta
    from aisha.storage.db import Database

    db = Database(cfg.data_dir / "t.db")

    class FakeManager:
        def __init__(self):
            self.calls = []
        async def _collect(self, bot, prompt, thread=None, interactive=False):
            self.calls.append((bot, prompt))
            return "did the job", None

    mgr = FakeManager()
    sched = Scheduler(cfg, db, mgr)
    job = sched.add("coordinator", "every 30 minutes", "check build")
    assert job["next_run"] is not None
    assert job["schedule"] == "every 30 minutes"

    # force it to be due, then tick
    past = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="minutes")
    db.mark_job(job["id"], next_run=past)
    import asyncio
    ran = asyncio.run(sched.tick())
    assert mgr.calls and mgr.calls[0][0] == "coordinator"
    assert any(r["id"] == job["id"] for r in ran)
    db.close()


def test_scheduled_job_rejects_bad_schedule(cfg):
    from aisha.storage.db import Database

    db = Database(cfg.data_dir / "t.db")

    class FakeManager:
        async def _collect(self, *a, **k):
            return "", None

    sched = Scheduler(cfg, db, FakeManager())
    try:
        sched.add("coordinator", "totally bogus", "x")
        assert False, "should have raised"
    except ValueError as e:
        assert "cannot parse schedule" in str(e)
    db.close()
