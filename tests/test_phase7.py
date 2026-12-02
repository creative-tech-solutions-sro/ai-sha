"""Tests for Phase 7: core/ui.py and core/browser.py."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from aisha.core.ui import (
    DevPreviewManager, spin_up_dev_preview,
    capture_visual_feedback, inject_visual_inspector_context,
    render_task_dag_and_replay, TaskDag, DevPreview,
    VisualFeedback, ElementContext, DagNode,
)
from aisha.core.browser import (
    BrowserEngine, attach_browser_engine, BrowserSession,
    PageInspection, get_browser_engine,
)


# ---------------------------------------------------------------------------
# DevPreviewManager
# ---------------------------------------------------------------------------


def test_spin_up_dev_preview_auto_detect_none(tmp_path: Path) -> None:
    mgr = DevPreviewManager()
    with pytest.raises(RuntimeError):
        mgr.spin_up_dev_preview(server_cmd=None, auto_detect=True, root=tmp_path)


def test_spin_up_dev_preview_explicit_command(tmp_path: Path) -> None:
    mgr = DevPreviewManager()
    # a command that exits immediately — preview still gets provisioned
    prev = mgr.spin_up_dev_preview(
        server_cmd="python -c \"import time; time.sleep(0.2)\"",
        port=0, auto_detect=False, root=tmp_path, name="t1")
    assert isinstance(prev, DevPreview)
    assert prev.port > 0
    assert prev.url == f"http://127.0.0.1:{prev.port}"
    assert prev.pid is not None
    # give the process a moment
    time.sleep(0.3)
    plist = mgr.list_previews()
    assert any(p["id"] == prev.id for p in plist)
    mgr.stop_all()


def test_stop_preview(tmp_path: Path) -> None:
    mgr = DevPreviewManager()
    prev = mgr.spin_up_dev_preview(
        server_cmd="python -c \"import time; time.sleep(5)\"",
        port=0, auto_detect=False, root=tmp_path)
    assert mgr.stop_preview(prev.id) is True
    assert mgr.stop_preview("nonexistent") is False


# ---------------------------------------------------------------------------
# capture_visual_feedback / inspector (about:blank — no network needed)
# ---------------------------------------------------------------------------


def test_capture_visual_feedback_blank(tmp_path: Path) -> None:
    fb = capture_visual_feedback("run-1", "about:blank",
                                 viewport_options={"width": 800, "height": 600},
                                 out_dir=tmp_path / "visual")
    assert isinstance(fb, VisualFeedback)
    assert fb.run_id == "run-1"
    assert fb.url == "about:blank"
    assert Path(fb.screenshot_path).is_file()
    assert fb.viewport == {"width": 800, "height": 600}


def test_inject_visual_inspector_context_blank(tmp_path: Path) -> None:
    ctx = inject_visual_inspector_context("run-1", "about:blank",
                                          "body",
                                          out_dir=tmp_path / "inspector")
    assert isinstance(ctx, ElementContext)
    assert ctx.selector == "body"
    assert ctx.tag == "body"
    assert ctx.outer_html
    assert ctx.bounding_box is not None


# ---------------------------------------------------------------------------
# TaskDag
# ---------------------------------------------------------------------------


def test_dag_add_and_status(tmp_path: Path) -> None:
    dag = TaskDag("run-1")
    n1 = dag.add_node("planner")
    n2 = dag.add_node("coder", parent_id=n1.id)
    n3 = dag.add_node("reviewer", parent_id=n1.id)
    assert n2.parent_id == n1.id
    assert n1.children == [n2.id, n3.id]

    dag.set_status(n1.id, "running")
    dag.set_status(n2.id, "done", result="wrote code")
    dag.set_status(n3.id, "error", error="boom")

    d = dag.to_dict()
    assert d["run_id"] == "run-1"
    assert d["nodes"][n1.id]["status"] == "running"
    assert d["nodes"][n2.id]["status"] == "done"
    assert d["nodes"][n2.id]["result"] == "wrote code"
    assert d["nodes"][n3.id]["status"] == "error"
    assert d["nodes"][n3.id]["error"] == "boom"
    assert set(d["root_ids"]) == {n1.id}


def test_dag_fork_from_node(tmp_path: Path) -> None:
    dag = TaskDag("run-1")
    n1 = dag.add_node("planner")
    n2 = dag.add_node("coder", parent_id=n1.id)
    dag.set_status(n2.id, "done", result="wrote code")

    fork = dag.fork_from_node(n2.id, "run-2", new_prompt="refactor code")
    assert fork.run_id == "run-2"
    fork_nodes = fork.to_dict()["nodes"]
    assert len(fork_nodes) == 1
    fn = fork_nodes[list(fork_nodes.keys())[0]]
    assert fn["name"] == "coder"
    assert fn["metadata"]["fork_prompt"] == "refactor code"
    assert fn["status"] == "pending"


def test_render_task_dag_and_replay(tmp_path: Path) -> None:
    from aisha.core.ui import get_dag
    dag = get_dag("run-x")
    dag.add_node("a")
    out = render_task_dag_and_replay("run-x")
    assert out["run_id"] == "run-x"
    assert "nodes" in out["dag"]
    assert out["fork"] is None

    fork_out = render_task_dag_and_replay(
        "run-x", interject_node=list(dag.nodes.keys())[0],
        new_prompt="new prompt")
    assert fork_out["fork"] is not None
    assert fork_out["fork"]["from_node"] is not None


# ---------------------------------------------------------------------------
# BrowserEngine (no real browser launch — test session management)
# ---------------------------------------------------------------------------


def test_browser_engine_singleton() -> None:
    e1 = get_browser_engine()
    e2 = get_browser_engine()
    assert e1 is e2


def test_browser_list_and_close_empty() -> None:
    eng = BrowserEngine()
    assert eng.list_sessions() == []


def test_browser_session_to_dict() -> None:
    s = BrowserSession(id="s1", mode="sandbox", url=None, cdp_url=None,
                       allowlist=("example.com",), paused=True,
                       pause_reason="captcha")
    d = s.to_dict()
    assert d["id"] == "s1"
    assert d["mode"] == "sandbox"
    assert d["paused"] is True
    assert d["pause_reason"] == "captcha"


def test_attach_browser_engine_unknown_mode() -> None:
    eng = BrowserEngine()
    with pytest.raises(ValueError):
        eng.attach_browser_engine(mode="weird")


def test_inspect_element_no_page() -> None:
    eng = BrowserEngine()
    try:
        # create a session without launching a page (sandbox launch may fail
        # without a browser binary); inspect_element should return error
        # gracefully
        session = eng.attach_browser_engine(mode="sandbox",
                                            allowlist=("example.com",))
        res = eng.inspect_element(session.id, "body")
        # either has element data or an error — never raises
        assert "error" in res or "selector" in res
    finally:
        # Playwright's sync driver parks a *running* asyncio loop on this
        # thread; without close_all() every later asyncio.run() in the
        # session fails with "cannot be called from a running event loop".
        eng.close_all()


def test_page_inspection_dataclass() -> None:
    insp = PageInspection(url="http://x", title="T", dom_snapshot="<html>",
                          console_errors=[], network=[],
                          captcha_detected=False, twofa_detected=False)
    assert insp.captcha_detected is False
    assert insp.twofa_detected is False
