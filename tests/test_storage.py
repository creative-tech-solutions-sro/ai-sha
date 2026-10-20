"""SQLite storage: sessions, messages + history(), FTS search, tasks, cron."""

from __future__ import annotations

from pathlib import Path

from aisha.storage.db import Database


def test_sessions_and_get_or_create(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    sid = db.create_session(bot="coder", channel="dm")
    assert sid
    again = db.get_or_create_session("coder", "dm")
    assert again == sid
    other = db.get_or_create_session("grok", "dm")
    assert other != sid
    db.close()


def test_add_message_and_history_roundtrip(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    sid = db.create_session(bot="", channel="dm")
    db.add_message(sid, "user", "hello")
    db.add_message(sid, "assistant", "hi there")
    hist = db.history(sid)
    assert [m["role"] for m in hist] == ["user", "assistant"]
    assert hist[0]["content"] == "hello"
    assert hist[1]["content"] == "hi there"
    db.close()


def test_history_preserves_tool_calls(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    sid = db.create_session()
    db.add_message(sid, "assistant", "",
                   tool_calls=[{"id": "c1", "name": "shell",
                                "arguments": {"command": "ls"}}])
    db.add_message(sid, "tool", "file1\nfile2", tool_call_id="c1", name="shell")
    hist = db.history(sid)
    assert hist[0]["tool_calls"][0]["function"]["name"] == "shell"
    assert hist[1]["role"] == "tool"
    assert hist[1]["tool_call_id"] == "c1"


def test_search_fts5(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    sid = db.create_session()
    db.add_message(sid, "user", "how do I configure the hermes backbone")
    db.add_message(sid, "assistant", "you edit aisha.toml under backbones")
    db.add_message(sid, "user", "unrelated weather talk")
    hits = db.search("hermes")
    assert hits
    assert "hermes" in hits[0]["content"].lower()
    none = db.search("zebra-unicorn")
    assert none == []
    db.close()


def test_message_count(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    sid = db.create_session()
    db.add_message(sid, "user", "a")
    db.add_message(sid, "assistant", "b")
    assert db.message_count(sid) == 2
    db.close()


def test_task_lifecycle(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    tid = db.create_task(from_bot="coordinator", to_bot="coder",
                         prompt="write a function", context={"lang": "py"},
                         hops=2)
    got = db.get_task(tid)
    assert got["to_bot"] == "coder"
    assert got["status"] == "pending"
    db.update_task(tid, status="complete", result="done: def f(): pass")
    got = db.get_task(tid)
    assert got["status"] == "complete"
    assert "def f" in got["result"]
    db.update_task(tid, status="failed")
    assert db.get_task(tid)["status"] == "failed"
    failed = db.list_tasks(status="failed")
    assert any(t["id"] == tid for t in failed)
    db.close()


def test_cron_job_persistence(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    jid = db.add_job(bot="coordinator", schedule="every 30 minutes",
                     prompt="check the build", deliver_to="#ops")
    jobs = db.list_jobs()
    job = next(j for j in jobs if j["id"] == jid)
    assert job["schedule"] == "every 30 minutes"
    assert job["deliver_to"] == "#ops"
    db.mark_job(jid, next_run="2030-01-01T00:00", last_run="2029-12-31T00:00")
    job = next(j for j in db.list_jobs() if j["id"] == jid)
    assert job["next_run"] == "2030-01-01T00:00"
    due = db.due_jobs("2030-01-01T01:00")
    assert any(j["id"] == jid for j in due)
    db.delete_job(jid)
    assert not any(j["id"] == jid for j in db.list_jobs())
    db.close()


def test_bus_log(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.log_bus(sender="coordinator", target="coder", kind="delegate",
               text="write tests", thread_id="t1")
    entries = db.bus_log()
    assert entries and entries[-1]["target"] == "coder"
    db.close()
