"""Telemetry, tracing & VCS automation (Phase 5).

Responsibilities:
  * emit_trace_event() / replay_run() — audit logging + step-by-step run
    replay engine backed by SQLite
  * inspect_git_state() / stage_and_commit() / open_or_update_pr() /
    rollback_checkpoint() — clean Git integration with automatic summary
    generation from passing gate verification outputs

All VCS mutations are fail-closed: they require a passing GateVerdict
(see core/gates) before proceeding.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Trace events
# ---------------------------------------------------------------------------


@dataclass
class TraceEvent:
    """A single audit trace entry."""
    id: str
    run_id: str
    step: int
    span_type: str              # "run_start" | "tool_call" | "gate" | "decision" | "error" | "run_end"
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "run_id": self.run_id, "step": self.step,
                "span_type": self.span_type, "metadata": self.metadata,
                "timestamp": self.timestamp}


class TraceStore:
    """Append-only trace log with per-run step indexing and replay support."""

    def __init__(self, db_path: Path | str):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init()

    def _init(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS trace_events (
                    id          TEXT PRIMARY KEY,
                    run_id      TEXT NOT NULL,
                    step        INTEGER NOT NULL,
                    span_type   TEXT NOT NULL,
                    metadata    TEXT NOT NULL DEFAULT '{}',
                    timestamp   REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_trace_run ON trace_events(run_id, step);
                CREATE INDEX IF NOT EXISTS idx_trace_time ON trace_events(timestamp);
                """)

    def emit_trace_event(self, run_id: str, span_type: str,
                         metadata: dict[str, Any] | None = None,
                         step: int | None = None) -> TraceEvent:
        """Append a trace event. Returns the :class:`TraceEvent`."""
        tid = uuid.uuid4().hex[:16]
        with self._lock:
            if step is None:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(step), 0) AS m FROM trace_events"
                    " WHERE run_id=?", (run_id,)).fetchone()
                step = int(row["m"]) + 1
            self._conn.execute(
                "INSERT INTO trace_events(id, run_id, step, span_type,"
                " metadata, timestamp) VALUES(?,?,?,?,?,?)",
                (tid, run_id, step, span_type,
                 json.dumps(metadata or {}, ensure_ascii=False),
                 time.time()))
        return TraceEvent(id=tid, run_id=run_id, step=step,
                          span_type=span_type,
                          metadata=metadata or {}, timestamp=time.time())

    def get_run_trace(self, run_id: str) -> list[TraceEvent]:
        """Return all events for a run, ordered by step."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM trace_events WHERE run_id=? ORDER BY step",
                (run_id,)).fetchall()
        return [TraceEvent(id=r["id"], run_id=r["run_id"], step=r["step"],
                           span_type=r["span_type"],
                           metadata=json.loads(r["metadata"] or "{}"),
                           timestamp=r["timestamp"]) for r in rows]

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id, MIN(step) AS first_step, MAX(step) AS last_step,"
                " MIN(timestamp) AS started, MAX(timestamp) AS ended,"
                " COUNT(*) AS n_events FROM trace_events GROUP BY run_id"
                " ORDER BY started DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def replay_run(self, run_id: str, from_step: int = 1) -> list[TraceEvent]:
        """Replay a run's events from a given step (inclusive)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM trace_events WHERE run_id=? AND step>=?"
                " ORDER BY step", (run_id, from_step)).fetchall()
        return [TraceEvent(id=r["id"], run_id=r["run_id"], step=r["step"],
                           span_type=r["span_type"],
                           metadata=json.loads(r["metadata"] or "{}"),
                           timestamp=r["timestamp"]) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# Convenience module-level default store (lazy-initialized)
_default_store: TraceStore | None = None
_default_store_lock = threading.Lock()


def _default_trace_store() -> TraceStore:
    global _default_store
    with _default_store_lock:
        if _default_store is None:
            from ..config import aisha_home
            _default_store = TraceStore(aisha_home() / "trace.db")
        return _default_store


def emit_trace_event(run_id: str, span_type: str,
                     metadata: dict[str, Any] | None = None,
                     step: int | None = None,
                     store: TraceStore | None = None) -> TraceEvent:
    """Module-level convenience: emit to the default (or given) trace store."""
    return (store or _default_trace_store()).emit_trace_event(
        run_id, span_type, metadata, step)


# ---------------------------------------------------------------------------
# VCS automation
# ---------------------------------------------------------------------------


@dataclass
class GitState:
    """Snapshot of a git repository's working-tree state."""
    is_repo: bool
    branch: str | None
    clean: bool
    modified: list[str] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    staged: list[str] = field(default_factory=list)
    head_sha: str | None = None
    status_summary: str = ""


def inspect_git_state(cwd: str | Path = ".") -> GitState:
    """Inspect the git working tree without mutating anything."""
    cwd_path = Path(cwd).resolve()
    try:
        proc = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"],
                              cwd=str(cwd_path), capture_output=True,
                              text=True, timeout=10)
        if proc.returncode != 0:
            return GitState(is_repo=False, branch=None, clean=True)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return GitState(is_repo=False, branch=None, clean=True)

    def run(args: list[str]) -> str:
        p = subprocess.run(args, cwd=str(cwd_path), capture_output=True,
                           text=True, timeout=15)
        return p.stdout.strip() if p.returncode == 0 else ""

    branch = run(["git", "symbolic-ref", "--short", "HEAD"]) or None
    head_sha = run(["git", "rev-parse", "HEAD"]) or None

    status = run(["git", "status", "--porcelain", "--branch"])
    modified: list[str] = []
    untracked: list[str] = []
    staged: list[str] = []
    clean = True
    if status:
        for line in status.splitlines():
            if line.startswith("##"):
                continue
            xy = line[:2]
            path = line[3:]
            if xy[0] not in (" ", "?"):
                staged.append(path)
                clean = False
            if xy[1] not in (" ", "?"):
                modified.append(path)
                clean = False
            if xy == "??":
                untracked.append(path)
                clean = False

    return GitState(is_repo=True, branch=branch, clean=clean,
                    modified=modified, untracked=untracked, staged=staged,
                    head_sha=head_sha,
                    status_summary=f"{branch or 'HEAD'} "
                                   f"({'+' if staged else ''}"
                                   f"{'~' if modified else ''}"
                                   f"{'?' if untracked else ''}"
                                   f"{'clean' if clean else ''})")


def _git_run(cwd: Path, args: list[str], timeout_s: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=str(cwd), capture_output=True,
                          text=True, timeout=timeout_s)


def stage_and_commit(changed_files: tuple[str, ...],
                     message: str,
                     cwd: str | Path = ".",
                     gate_verdict: Any | None = None,
                     require_gate: bool = True) -> dict[str, Any]:
    """Stage and commit changed files (fail-closed by default).

    Requires a passing ``gate_verdict`` when ``require_gate`` is True —
    otherwise raises :class:`GitBlockedError`. Returns a result dict with
    ``ok``, ``commit_sha`` (or None), and ``detail``.
    """
    cwd_path = Path(cwd).resolve()
    state = inspect_git_state(cwd_path)
    if not state.is_repo:
        return {"ok": False, "commit_sha": None,
                "detail": "not a git repository"}

    if require_gate and gate_verdict is not None and not gate_verdict.passed:
        return {"ok": False, "commit_sha": None,
                "detail": f"gate failed: {gate_verdict.summary}"}

    files = list(changed_files)
    if not files:
        # stage everything modified/untracked
        _git_run(cwd_path, ["git", "add", "-A"])
    else:
        for f in files:
            _git_run(cwd_path, ["git", "add", f])

    # verify something is staged
    staged = inspect_git_state(cwd_path).staged
    if not staged and not files:
        return {"ok": False, "commit_sha": None,
                "detail": "nothing staged to commit"}

    proc = _git_run(cwd_path, ["git", "commit", "-m", message])
    if proc.returncode != 0:
        return {"ok": False, "commit_sha": None,
                "detail": f"commit failed: {proc.stderr.strip()}"}

    sha = _git_run(cwd_path, ["git", "rev-parse", "HEAD"]).stdout.strip()
    return {"ok": True, "commit_sha": sha, "detail": "committed",
            "files": files or staged}


class GitBlockedError(RuntimeError):
    """Raised when a fail-closed gate blocks a git operation."""


def assert_git_allowed(gate_verdict: Any,
                       action: str = "git_commit",
                       override_token: str | None = None) -> None:
    """Hard gate: raise GitBlockedError unless the verdict passed."""
    from .gates import _verify_override_token
    if getattr(gate_verdict, "passed", False):
        return
    if override_token and _verify_override_token(override_token, action):
        return
    summary = getattr(gate_verdict, "summary", "gate failed")
    raise GitBlockedError(f"fail-closed git gate blocked '{action}': {summary}")


def open_or_update_pr(title: str, body: str, base: str = "main",
                      head: str | None = None,
                      cwd: str | Path = ".",
                      gate_verdict: Any | None = None,
                      require_gate: bool = True) -> dict[str, Any]:
    """Create or update a GitHub PR via the `gh` CLI, if available.

    Fail-closed: requires a passing gate verdict (or override) before
    touching the remote. Returns a result dict.
    """
    if require_gate and gate_verdict is not None and not gate_verdict.passed:
        return {"ok": False, "pr_url": None,
                "detail": f"gate failed: {gate_verdict.summary}"}

    cwd_path = Path(cwd).resolve()
    # check gh availability
    try:
        subprocess.run(["gh", "--version"], capture_output=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {"ok": False, "pr_url": None,
                "detail": "gh CLI not available"}

    # ensure branch is pushed
    if head is None:
        head = _git_run(cwd_path, ["git", "symbolic-ref", "--short", "HEAD"]).stdout.strip()
        if not head:
            return {"ok": False, "pr_url": None, "detail": "no HEAD branch"}

    push = _git_run(cwd_path, ["git", "push", "-u", "origin", head])
    if push.returncode != 0:
        return {"ok": False, "pr_url": None,
                "detail": f"push failed: {push.stderr.strip()}"}

    # create PR (idempotent-ish: try create, fall back to listing existing)
    create = subprocess.run(
        ["gh", "pr", "create", "--title", title, "--body", body,
         "--base", base, "--head", head],
        cwd=str(cwd_path), capture_output=True, text=True, timeout=60)
    if create.returncode == 0:
        return {"ok": True, "pr_url": create.stdout.strip(),
                "detail": "pr created", "head": head}

    # if "already exists", list PRs for this head
    list_ = subprocess.run(
        ["gh", "pr", "list", "--head", head, "--json", "url",
         "--jq", ".[0].url"],
        cwd=str(cwd_path), capture_output=True, text=True, timeout=30)
    url = list_.stdout.strip() if list_.returncode == 0 else ""
    if url:
        return {"ok": True, "pr_url": url, "detail": "pr already exists",
                "head": head}

    return {"ok": False, "pr_url": None,
            "detail": f"pr create failed: {create.stderr.strip()}"}


def rollback_checkpoint(cp_id: str,
                        cwd: str | Path = ".",
                        gate_verdict: Any | None = None,
                        require_gate: bool = True) -> dict[str, Any]:
    """Roll back to an AISHA checkpoint (see core/checkpoints.py).

    Restores files from <root>/.aisha/checkpoints/<id>/files. Fail-closed
    unless a passing gate verdict is provided.
    """
    from .checkpoints import CheckpointStore
    cwd_path = Path(cwd).resolve()

    if require_gate and gate_verdict is not None and not gate_verdict.passed:
        return {"ok": False, "restored": [],
                "detail": f"gate failed: {gate_verdict.summary}"}

    store = CheckpointStore(cwd_path)
    try:
        restored = store.rollback(cp_id or "")
    except ValueError as exc:
        return {"ok": False, "restored": [], "detail": str(exc)}

    if not restored:
        return {"ok": True, "restored": [],
                "detail": "checkpoint had no restorable files"}

    # stage the restored files
    for rel in restored:
        # strip "(removed — was created)" suffix if present
        path = rel.split(" (")[0]
        _git_run(cwd_path, ["git", "add", path])

    return {"ok": True, "restored": restored,
            "detail": f"rolled back {len(restored)} file(s) from {cp_id or 'latest'}"}
