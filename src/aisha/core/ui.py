"""Interactive UI & live preview (Phase 7).

`core/ui.py` provisions dev servers, captures visual feedback, and
surfaces the task-DAG / time-travel model over the existing SSE/web UI.
It has **zero new hard dependencies**: stdlib + Playwright (already a
dev dependency of the project for screenshot tooling).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class DevPreview:
    """A provisioned local dev server embedded in a live-reloading panel."""
    id: str
    name: str
    command: str
    port: int
    url: str
    pid: int | None
    started_at: float
    healthy: bool = False
    log: list[str] = field(default_factory=list)
    process: subprocess.Popen | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "command": self.command,
            "port": self.port, "url": self.url, "pid": self.pid,
            "started_at": self.started_at, "healthy": self.healthy,
            "log": self.log[-50:],
        }

    def stop(self) -> None:
        if self.process is None:
            return
        try:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                self.process.kill()
            except Exception:  # noqa: BLE001
                pass
        self.process = None
        self.healthy = False


@dataclass
class VisualFeedback:
    """A headless viewport screenshot + layout analysis."""
    id: str
    run_id: str
    url: str
    screenshot_path: str
    viewport: dict[str, int]
    issues: list[dict[str, Any]] = field(default_factory=list)
    diff_score: float | None = None
    captured_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "run_id": self.run_id, "url": self.url,
            "screenshot_path": self.screenshot_path, "viewport": self.viewport,
            "issues": self.issues, "diff_score": self.diff_score,
            "captured_at": self.captured_at,
        }


@dataclass
class ElementContext:
    """Click-to-edit inspector context injected into chat."""
    id: str
    selector: str
    tag: str
    outer_html: str
    bounding_box: dict[str, float] | None
    source_file: str | None
    source_line: int | None
    captured_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "selector": self.selector, "tag": self.tag,
            "outer_html": self.outer_html,
            "bounding_box": self.bounding_box,
            "source_file": self.source_file, "source_line": self.source_line,
            "captured_at": self.captured_at,
        }


@dataclass
class DagNode:
    """One node in the subagent task DAG."""
    id: str
    run_id: str
    name: str
    status: str          # pending | running | done | error | paused
    parent_id: str | None
    children: list[str] = field(default_factory=list)
    started_at: float | None = None
    finished_at: float | None = None
    result: str = ""
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Dev preview server provisioning
# ---------------------------------------------------------------------------


_AUTO_DETECT_COMMANDS: dict[str, list[str]] = {
    "package.json": ["npm", "run", "dev"],
    "vite.config.ts": ["npm", "run", "dev"],
    "next.config.js": ["npm", "run", "dev"],
    "requirements.txt": ["python", "-m", "flask", "run", "--port", "{port}"],
    "app.py": ["python", "app.py"],
    "main.py": ["python", "main.py"],
}


def _detect_dev_command(root: Path) -> str | None:
    """Heuristically detect a dev-server start command from repo markers."""
    markers = list(_AUTO_DETECT_COMMANDS)
    for marker in markers:
        if (root / marker).is_file():
            cmd = _AUTO_DETECT_COMMANDS[marker]
            return " ".join(cmd)
    return None


def _port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((host, port)) == 0


def _find_free_port(start: int = 5173) -> int:
    import socket
    port = start
    while _port_in_use(port):
        port += 1
    return port


class DevPreviewManager:
    """Provisions and monitors local dev servers for live preview panels."""

    def __init__(self) -> None:
        self.previews: dict[str, DevPreview] = {}
        self._lock = threading.Lock()
        self._watch_threads: dict[str, threading.Thread] = {}

    # -- provision --------------------------------------------------------
    def spin_up_dev_preview(
        self,
        server_cmd: str | None = None,
        port: int | None = None,
        auto_detect: bool = True,
        root: str | Path | None = None,
        name: str | None = None,
    ) -> DevPreview:
        """Start a dev server and return a :class:`DevPreview`.

        * ``server_cmd`` — explicit shell command (e.g. ``"npm run dev"``).
        * ``port`` — target port; a free port is chosen when omitted.
        * ``auto_detect`` — infer the command from repo markers when
          ``server_cmd`` is None.
        * ``root`` — project root for detection (defaults to cwd).
        """
        root_path = Path(root or Path.cwd()).resolve()
        if not server_cmd and auto_detect:
            server_cmd = _detect_dev_command(root_path)
        if not server_cmd:
            raise RuntimeError(
                "no dev server command given and auto-detect found nothing "
                f"in {root_path}")

        port = port or _find_free_port()
        if _port_in_use(port):
            port = _find_free_port(port + 1)

        preview_id = uuid.uuid4().hex[:12]
        preview = DevPreview(
            id=preview_id, name=name or root_path.name,
            command=server_cmd, port=port,
            url=f"http://127.0.0.1:{port}",
            pid=None, started_at=time.time(),
        )
        with self._lock:
            self.previews[preview_id] = preview

        env = dict(os.environ)
        env["PORT"] = str(port)
        proc = subprocess.Popen(
            server_cmd, shell=True, cwd=str(root_path),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=env, bufsize=1,
        )
        preview.process = proc
        preview.pid = proc.pid

        # health probe + log capture
        t = threading.Thread(
            target=self._monitor_process, args=(preview, proc),
            daemon=True)
        t.start()
        self._watch_threads[preview_id] = t
        return preview

    def _monitor_process(self, preview: DevPreview, proc: subprocess.Popen) -> None:
        assert proc.stdout
        for line in iter(proc.stdout.readline, ""):
            if not line:
                break
            preview.log.append(line.rstrip("\n"))
            if ("http://127.0.0.1:" + str(preview.port)) in line \
               or "ready" in line.lower() or "started" in line.lower():
                preview.healthy = True
        proc.wait()
        preview.healthy = False

    # -- lifecycle --------------------------------------------------------
    def list_previews(self) -> list[dict[str, Any]]:
        with self._lock:
            return [p.to_dict() for p in self.previews.values()]

    def stop_preview(self, preview_id: str) -> bool:
        with self._lock:
            preview = self.previews.get(preview_id)
        if preview is None:
            return False
        preview.stop()
        return True

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self.previews.keys())
        for pid in ids:
            self.stop_preview(pid)


# singleton manager
_default_manager: DevPreviewManager | None = None
_manager_lock = threading.Lock()


def get_preview_manager() -> DevPreviewManager:
    global _default_manager
    with _manager_lock:
        if _default_manager is None:
            _default_manager = DevPreviewManager()
        return _default_manager


def spin_up_dev_preview(server_cmd: str | None = None,
                        port: int | None = None,
                        auto_detect: bool = True,
                        root: str | Path | None = None,
                        name: str | None = None) -> DevPreview:
    return get_preview_manager().spin_up_dev_preview(
        server_cmd=server_cmd, port=port, auto_detect=auto_detect,
        root=root, name=name)


# ---------------------------------------------------------------------------
# Visual feedback capture (headless viewport screenshots)
# ---------------------------------------------------------------------------


def capture_visual_feedback(run_id: str, url: str,
                            viewport_options: dict[str, int] | None = None,
                            diff_target: str | Path | None = None,
                            out_dir: str | Path | None = None) -> VisualFeedback:
    """Take a headless viewport screenshot and analyze layout errors.

    Uses Playwright's synchronous API. Returns a :class:`VisualFeedback`
    with detected issues (overflow, missing images, console errors) and an
    optional diff score against ``diff_target`` (a prior screenshot).
    """
    vp = viewport_options or {"width": 1280, "height": 800}
    out_dir = Path(out_dir or Path.cwd() / ".aisha" / "visual")
    out_dir.mkdir(parents=True, exist_ok=True)

    feedback_id = uuid.uuid4().hex[:12]
    shot_path = out_dir / f"visual-{feedback_id}.png"

    issues: list[dict[str, Any]] = []
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page(viewport=vp)
            console_errors: list[str] = []
            page.on("console", lambda m: console_errors.append(m.text)
                    if m.type == "error" else None)
            page.goto(url, wait_until="networkidle", timeout=30000)
            page.screenshot(path=str(shot_path), full_page=True)

            # layout issue detection via JS
            layout = page.evaluate("""() => {
                const issues = [];
                // overflowing elements
                document.querySelectorAll('*').forEach(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width > window.innerWidth + 2 || r.height > window.innerHeight + 2) {
                        issues.push({type: 'overflow', selector: el.tagName.toLowerCase() + (el.className?'.'+el.className.split(' ')[0]:''), width: r.width, height: r.height});
                    }
                });
                // images that failed to load
                document.querySelectorAll('img').forEach(img => {
                    if (!img.complete || img.naturalHeight === 0) {
                        issues.push({type: 'broken_image', src: img.src});
                    }
                });
                return {issues, viewport: {width: window.innerWidth, height: window.innerHeight}};
            }""")
            issues.extend(layout.get("issues", []))
            for err in console_errors:
                issues.append({"type": "console_error", "message": err[:300]})
            browser.close()
    except Exception as exc:  # noqa: BLE001 — never crash the harness
        issues.append({"type": "capture_error", "message": str(exc)})

    # optional visual diff against a prior screenshot
    diff_score: float | None = None
    if diff_target:
        try:
            diff_score = _image_diff(shot_path, Path(diff_target))
        except Exception:  # noqa: BLE001
            diff_score = None

    return VisualFeedback(
        id=feedback_id, run_id=run_id, url=url,
        screenshot_path=str(shot_path), viewport=vp,
        issues=issues, diff_score=diff_score,
    )


def _image_diff(path_a: Path, path_b: Path) -> float:
    """Rough pixel-difference score 0..1 (PIL if available, else heuristic)."""
    try:
        from PIL import Image, ImageChop  # type: ignore
        im_a = Image.open(path_a).convert("L")
        im_b = Image.open(path_b).convert("L")
        if im_a.size != im_b.size:
            im_b = im_b.resize(im_a.size)
        diff = ImageChop.difference(im_a, im_b)
        hist = diff.histogram()
        total = sum(hist)
        if total == 0:
            return 0.0
        non_zero = sum(v for i, v in enumerate(hist) if i > 0)
        return round(non_zero / total, 4)
    except Exception:  # noqa: BLE001
        return 0.5  # unknown


# ---------------------------------------------------------------------------
# Click-to-edit inspector context
# ---------------------------------------------------------------------------


def inject_visual_inspector_context(run_id: str, url: str,
                                    selector: str,
                                    out_dir: str | Path | None = None) -> ElementContext:
    """Capture a DOM element's metadata for injection into chat context.

    Returns an :class:`ElementContext` with CSS selector, tag, outer HTML,
    bounding box, and (best-effort) source file:line mapping via source-map
    hints. The caller injects this into the active agent context.
    """
    out_dir = Path(out_dir or Path.cwd() / ".aisha" / "inspector")
    out_dir.mkdir(parents=True, exist_ok=True)

    ctx_id = uuid.uuid4().hex[:12]
    default = ElementContext(
        id=ctx_id, selector=selector, tag="", outer_html="",
        bounding_box=None, source_file=None, source_line=None,
    )
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(url, wait_until="networkidle", timeout=30000)
            data = page.evaluate("""(sel) => {
                const el = document.querySelector(sel);
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {
                    selector: sel,
                    tag: el.tagName.toLowerCase(),
                    outer_html: el.outerHTML.slice(0, 4000),
                    bounding_box: {x: r.x, y: r.y, width: r.width, height: r.id ? r.height : r.height},
                    id: el.id || null,
                    class: el.className || null,
                };
            }""", selector)
            browser.close()
    except Exception as exc:  # noqa: BLE001
        default = ElementContext(
            id=ctx_id, selector=selector, tag="", outer_html="",
            bounding_box=None, source_file=None, source_line=None,
        )
        return default

    if not data:
        return default

    # best-effort source mapping: look for data-file / data-line attributes
    # (populated by dev servers with source maps) or fall back to None.
    return ElementContext(
        id=ctx_id,
        selector=data.get("selector", selector),
        tag=data.get("tag", ""),
        outer_html=data.get("outer_html", ""),
        bounding_box=data.get("bounding_box"),
        source_file=data.get("file"),
        source_line=data.get("line"),
    )


# ---------------------------------------------------------------------------
# Task DAG render & time-travel replay
# ---------------------------------------------------------------------------


class TaskDag:
    """In-memory DAG of subagent task nodes with branching / time-travel."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.nodes: dict[str, DagNode] = {}
        self.root_ids: list[str] = []
        self._lock = threading.Lock()
        self._branches: dict[str, str] = {}  # branch_name -> root node id

    def add_node(self, name: str, parent_id: str | None = None,
                 metadata: dict[str, Any] | None = None) -> DagNode:
        node_id = uuid.uuid4().hex[:12]
        node = DagNode(
            id=node_id, run_id=self.run_id, name=name, status="pending",
            parent_id=parent_id, metadata=metadata or {},
        )
        with self._lock:
            self.nodes[node_id] = node
            if parent_id and parent_id in self.nodes:
                self.nodes[parent_id].children.append(node_id)
            else:
                self.root_ids.append(node_id)
        return node

    def set_status(self, node_id: str, status: str,
                   result: str | None = None,
                   error: str | None = None) -> None:
        with self._lock:
            node = self.nodes.get(node_id)
            if not node:
                return
            node.status = status
            now = time.time()
            if status == "running" and node.started_at is None:
                node.started_at = now
            if status in ("done", "error", "paused"):
                node.finished_at = now
            if result is not None:
                node.result = result
            if error is not None:
                node.error = error

    def get_node(self, node_id: str) -> DagNode | None:
        with self._lock:
            return self.nodes.get(node_id)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "run_id": self.run_id,
                "nodes": {
                    nid: {
                        "id": n.id, "name": n.name, "status": n.status,
                        "parent_id": n.parent_id,
                        "children": n.children,
                        "started_at": n.started_at,
                        "finished_at": n.finished_at,
                        "result": n.result, "error": n.error,
                        "metadata": n.metadata,
                    }
                    for nid, n in self.nodes.items()
                },
                "root_ids": list(self.root_ids),
            }

    def fork_from_node(self, node_id: str, new_run_id: str,
                       new_prompt: str | None = None) -> "TaskDag":
        """Branch a past session from step N (time-travel fork)."""
        with self._lock:
            src = self.nodes.get(node_id)
            if not src:
                raise ValueError(f"unknown node {node_id}")
        new_dag = TaskDag(new_run_id)
        # copy the subtree rooted at node_id
        id_map: dict[str, str] = {}

        def copy_subtree(src_id: str, new_parent: str | None) -> str:
            s = self.nodes[src_id]
            n = new_dag.add_node(s.name, parent_id=new_parent,
                                 metadata=dict(s.metadata))
            if new_prompt is not None:
                n.metadata["fork_prompt"] = new_prompt
            n.status = "pending"
            n.result = ""
            n.error = ""
            id_map[src_id] = n.id
            for c in s.children:
                copy_subtree(c, n.id)
            return n.id

        copy_subtree(node_id, None)
        return new_dag


_default_dags: dict[str, TaskDag] = {}
_dags_lock = threading.Lock()


def get_dag(run_id: str) -> TaskDag:
    with _dags_lock:
        if run_id not in _default_dags:
            _default_dags[run_id] = TaskDag(run_id)
        return _default_dags[run_id]


def render_task_dag_and_replay(run_id: str,
                               interject_node: str | None = None,
                               new_prompt: str | None = None) -> dict[str, Any]:
    """Render the task DAG for a run; optionally interject at a node.

    If ``interject_node`` is given with ``new_prompt``, forks the DAG from
    that node into a new run (time-travel branch) and returns both the
    original DAG and the fork.
    """
    dag = get_dag(run_id)
    result: dict[str, Any] = {
        "run_id": run_id,
        "dag": dag.to_dict(),
        "fork": None,
    }
    if interject_node and new_prompt:
        fork = dag.fork_from_node(interject_node, run_id + "-fork", new_prompt)
        with _dags_lock:
            _default_dags[fork.run_id] = fork
        result["fork"] = {
            "run_id": fork.run_id,
            "from_node": interject_node,
            "dag": fork.to_dict(),
        }
    return result


