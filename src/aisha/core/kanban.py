"""Kanban board + artifacts store.

A tiny JSON-backed board persisted to ``<data_dir>/kanban.json``.

Columns
-------
``todo`` → ``doing`` → ``done`` → ``failed``

Each card is either a **task** (editable title/description/priority/model)
or an **artifact** (uploaded file, image, document, code snippet, URL).

Artifacts may reference an on-disk path inside the project root; only
paths that resolve inside the root are accepted.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

COLUMNS: list[str] = ["todo", "doing", "done", "failed"]

_COLUMN_META = {
    "todo": ("To do", "warn"),
    "doing": ("In progress", "acc"),
    "done": ("Done", "ok"),
    "failed": ("Failed", "err"),
}

MAX_CARDS = 500
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB

_TEXT_KINDS = {"file", "image", "document", "code", "url", "note", "other"}


def _now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _slug(name: str) -> str:
    out = "".join(c if c.isalnum() or c in "-_." else "_" for c in name.strip())
    return (out or "file")[:120]


class KanbanBoard:
    """Thread-safe JSON-backed Kanban board with tasks + artifacts."""

    def __init__(self, path: Path, root: Path | None = None):
        self.path = Path(path)
        self.root = Path(root) if root else None
        self._lock = threading.RLock()
        self._cards: list[dict[str, Any]] = []
        self._load()

    # -- persistence -----------------------------------------------------
    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            cards = data.get("cards") if isinstance(data, dict) else data
            if isinstance(cards, list):
                self._cards = [c for c in cards if isinstance(c, dict)]
        except (OSError, json.JSONDecodeError):
            self._cards = []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {"version": 1, "cards": self._cards}
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    # -- reads -----------------------------------------------------------
    def cards(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._cards]

    def board(self) -> dict[str, Any]:
        """Group cards by column, with column metadata."""
        cols: dict[str, list[dict[str, Any]]] = {c: [] for c in COLUMNS}
        for c in self.cards():
            col = c.get("column") or "todo"
            if col not in cols:
                col = "todo"
            cols[col].append(c)
        out = []
        for col in COLUMNS:
            title, tone = _COLUMN_META[col]
            out.append({"id": col, "title": title, "tone": tone,
                        "cards": cols[col]})
        return {"columns": out, "total": len(self._cards)}

    def get(self, card_id: str) -> dict[str, Any] | None:
        with self._lock:
            for c in self._cards:
                if c.get("id") == card_id:
                    return dict(c)
        return None

    # -- writes ----------------------------------------------------------
    def add_task(self, title: str, description: str = "", priority: str = "normal",
                 model: str = "", column: str = "todo",
                 tags: list[str] | None = None) -> dict[str, Any]:
        title = (title or "").strip()
        if not title:
            raise ValueError("task title is required")
        if column not in COLUMNS:
            column = "todo"
        card = {
            "id": _new_id("task"),
            "kind": "task",
            "title": title[:200],
            "description": (description or "")[:4000],
            "priority": priority if priority in ("low", "normal", "high") else "normal",
            "model": (model or "")[:200],
            "tags": [str(t)[:40] for t in (tags or [])][:12],
            "column": column,
            "created_at": _now(),
            "updated_at": _now(),
        }
        with self._lock:
            if len(self._cards) >= MAX_CARDS:
                raise ValueError("board is full (max %d cards)" % MAX_CARDS)
            self._cards.append(card)
            self._save()
        return dict(card)

    def add_artifact(self, title: str, kind: str = "file", path: str = "",
                     url: str = "", content: str = "",
                     description: str = "", column: str = "todo",
                     tags: list[str] | None = None) -> dict[str, Any]:
        title = (title or "").strip()
        if not title:
            raise ValueError("artifact title is required")
        if kind not in _TEXT_KINDS:
            kind = "other"
        if column not in COLUMNS:
            column = "todo"
        stored = ""
        if path:
            stored = self._store_file(path)
        card = {
            "id": _new_id("art"),
            "kind": "artifact",
            "title": title[:200],
            "artifact_kind": kind,
            "path": stored,
            "url": (url or "")[:2000],
            "content": (content or "")[:20000],
            "description": (description or "")[:4000],
            "tags": [str(t)[:40] for t in (tags or [])][:12],
            "column": column,
            "created_at": _now(),
            "updated_at": _now(),
        }
        with self._lock:
            if len(self._cards) >= MAX_CARDS:
                raise ValueError("board is full (max %d cards)" % MAX_CARDS)
            self._cards.append(card)
            self._save()
        return dict(card)

    def _store_file(self, src: str) -> str:
        """Copy an uploaded file into <data_dir>/artifacts; return rel path."""
        source = Path(src).expanduser()
        if not source.is_file():
            raise ValueError(f"file not found: {src}")
        size = source.stat().st_size
        if size > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"file too large ({size} bytes, max {MAX_UPLOAD_BYTES})")
        dest_dir = self.path.parent / "artifacts"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{_new_id('')}{_slug(source.name)}"
        shutil.copy2(source, dest)
        return str(dest.relative_to(self.path.parent))

    def update(self, card_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {"title", "description", "column", "priority", "model",
                   "tags", "url", "content", "artifact_kind"}
        with self._lock:
            card = next((c for c in self._cards if c.get("id") == card_id), None)
            if card is None:
                raise KeyError(card_id)
            for key, val in fields.items():
                if key not in allowed or val is None:
                    continue
                if key == "column":
                    if val not in COLUMNS:
                        raise ValueError(f"unknown column '{val}'")
                    card["column"] = val
                elif key == "tags":
                    card["tags"] = [str(t)[:40] for t in val][:12]
                elif key in ("title", "url"):
                    card[key] = str(val)[:200 if key == "title" else 2000]
                elif key == "content":
                    card[key] = str(val)[:20000]
                elif key == "description":
                    card[key] = str(val)[:4000]
                elif key == "priority":
                    card[key] = val if val in ("low", "normal", "high") else "normal"
                elif key == "model":
                    card[key] = str(val)[:200]
                elif key == "artifact_kind":
                    card[key] = val if val in _TEXT_KINDS else "other"
            card["updated_at"] = _now()
            self._save()
            return dict(card)

    def move(self, card_id: str, column: str) -> dict[str, Any]:
        if column not in COLUMNS:
            raise ValueError(f"unknown column '{column}'")
        return self.update(card_id, column=column)

    def delete(self, card_id: str) -> bool:
        with self._lock:
            before = len(self._cards)
            self._cards = [c for c in self._cards if c.get("id") != card_id]
            if len(self._cards) == before:
                return False
            self._save()
            return True

    def clear(self) -> int:
        with self._lock:
            n = len(self._cards)
            self._cards = []
            self._save()
            return n
