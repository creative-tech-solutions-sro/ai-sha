"""Tests for Phase 5 core/observability.py — trace store and VCS automation."""

from __future__ import annotations

import os
import tempfile

from aisha.core.observability import (
    TraceStore, emit_trace_event, inspect_git_state,
    GitBlockedError,
)
from aisha.core.gates import GateVerdict


# ---------------------------------------------------------------------------
# TraceStore
# ---------------------------------------------------------------------------


def test_trace_store_emit_and_replay(tmp_path):
    db = tmp_path / "trace.db"
    ts = TraceStore(db)
    e1 = ts.emit_trace_event("run-1", "run_start", {"model": "nim"})
    e2 = ts.emit_trace_event("run-1", "tool_call", {"tool": "read_file"})
    e3 = ts.emit_trace_event("run-2", "run_start", {"model": "ollama"})

    trace = ts.get_run_trace("run-1")
    assert len(trace) == 2
    assert trace[0].span_type == "run_start"
    assert trace[1].span_type == "tool_call"
    assert trace[0].step == 1
    assert trace[1].step == 2

    runs = ts.list_runs()
    assert len(runs) == 2
    run_ids = {r["run_id"] for r in runs}
    assert run_ids == {"run-1", "run-2"}

    replayed = ts.replay_run("run-1", from_step=2)
    assert len(replayed) == 1
    assert replayed[0].step == 2

    ts.close()


def test_emit_trace_event_module_level():
    ev = emit_trace_event("run-x", "decision", {"choice": "local"})
    assert ev.run_id == "run-x"
    assert ev.span_type == "decision"
    assert ev.metadata["choice"] == "local"


# ---------------------------------------------------------------------------
# inspect_git_state
# ---------------------------------------------------------------------------


def test_inspect_git_state_repo(tmp_path):
    # init a git repo in tmp_path
    os.system(f'git -C "{tmp_path}" init -q')
    os.system(f'git -C "{tmp_path}" config user.email "t@t.com"')
    os.system(f'git -C "{tmp_path}" config user.name "test"')
    gs = inspect_git_state(tmp_path)
    assert gs.is_repo is True
    assert gs.branch in ("main", "master")
    assert gs.clean is True


# ---------------------------------------------------------------------------
# GitBlockedError
# ---------------------------------------------------------------------------


def test_git_blocked_error_raise():
    verdict = GateVerdict(passed=False, gates=[], summary="gate failed")
    try:
        raise GitBlockedError(f"blocked: {verdict.summary}")
    except GitBlockedError as exc:
        assert "gate failed" in str(exc)
