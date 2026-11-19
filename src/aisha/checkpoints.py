"""File-change checkpoints with rollback (Hermes-style safety net).

Before a write tool touches a file, its current content is snapshotted into
``.aisha/checkpoints/<id>/``. ``/rollback`` (CLI) or ``POST /api/rollback``
restores the files — files the tool *created* are removed instead.
"""

from __future__ import annotations

import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

MAX_CHECKPOINTS = 50


class CheckpointStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.dir = self.root / ".aisha" / "checkpoints"

    # -- capture ---------------------------------------------------------
    def snapshot(self, paths: Iterable[Path], reason: str = "") -> str | None:
        """Snapshot current contents (or planned creation) of paths.

        Returns the checkpoint id, or None when nothing was saved.
        """
        entries: list[dict[str, Any]] = []
        cp_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        cp_dir = self.dir / cp_id / "files"
        saved = 0
        for raw in paths:
            try:
                p = Path(raw).resolve()
                rel = str(p.relative_to(self.root))
            except (ValueError, OSError):
                continue                      # outside the project root
            if p.is_file():
                dest = cp_dir / rel
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dest)
                except OSError:
                    continue
                entries.append({"path": rel, "created": False})
                saved += 1
            elif not p.exists():
                entries.append({"path": rel, "created": True})
                saved += 1
        if not saved:
            return None
        meta_dir = self.dir / cp_id
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / "meta.json").write_text(json.dumps(
            {"id": cp_id, "time": time.time(), "reason": reason,
             "files": entries}, indent=2), encoding="utf-8")
        self._prune()
        return cp_id

    # -- inspection -------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        """Checkpoints, newest first."""
        out: list[dict[str, Any]] = []
        if not self.dir.is_dir():
            return out
        for child in sorted(self.dir.iterdir(), reverse=True):
            meta = child / "meta.json"
            if not meta.is_file():
                continue
            try:
                out.append(json.loads(meta.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def latest_id(self) -> str:
        items = self.list()
        return items[0]["id"] if items else ""

    # -- restore ----------------------------------------------------------
    def rollback(self, cp_id: str) -> list[str]:
        """Restore a checkpoint's files (created files are removed).

        Returns the affected relative paths. Raises ValueError on bad id.
        """
        cp_id = cp_id or self.latest_id()
        meta_path = self.dir / cp_id / "meta.json"
        if not cp_id or not meta_path.is_file():
            raise ValueError(f"unknown checkpoint '{cp_id}'")
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        restored: list[str] = []
        for entry in data.get("files", []):
            rel = str(entry.get("path") or "")
            if not rel:
                continue
            target = self.root / rel
            if entry.get("created"):
                try:
                    if target.is_file():
                        target.unlink()
                    restored.append(f"{rel} (removed — was created)")
                except OSError:
                    continue
            else:
                src = self.dir / cp_id / "files" / rel
                if not src.is_file():
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, target)
                except OSError:
                    continue
                restored.append(rel)
        return restored

    # -- housekeeping -------------------------------------------------------
    def _prune(self) -> None:
        items = self.list()
        for stale in items[MAX_CHECKPOINTS:]:
            shutil.rmtree(self.dir / stale.get("id", ""), ignore_errors=True)
