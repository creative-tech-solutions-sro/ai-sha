"""ChromaDB vector memory — RAG-backed long-term memory for AISHA.

ChromaDB is an *optional* dependency: everything here degrades gracefully
when it is not installed. The settings UI can install it in the background
(:func:`start_install`) and then use :class:`VectorMemory` to store and
retrieve memory snippets by semantic similarity.

Layout:
    <data_dir>/chroma/               PersistentClient storage
    <data_dir>/chroma-install.log    pip install log (background install)

Collection:
    aisha_memory  ids = sha1(source|text), documents = text,
                  metadatas = {source, agent?, file?, kind, ts}
"""

from __future__ import annotations

import hashlib
import importlib
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..config import AishaConfig

COLLECTION = "aisha_memory"

# ---------------------------------------------------------------------------
# install (background pip)
# ---------------------------------------------------------------------------

_INSTALL: dict[str, Any] = {
    "state": "idle",       # idle | running | done | failed
    "log": [],
    "started": None,
    "ended": None,
    "returncode": None,
}
_INSTALL_LOCK = threading.Lock()


def chroma_status() -> tuple[bool, str | None]:
    """(installed, version) — re-probes the live interpreter each call."""
    try:
        importlib.invalidate_caches()
        import chromadb  # noqa: PLC0415 — optional dependency
        return True, str(getattr(chromadb, "__version__", "unknown"))
    except Exception:  # noqa: BLE001 — missing or broken install
        return False, None


def install_log_path(config: AishaConfig) -> Path:
    return Path(config.data_dir) / "chroma-install.log"


def install_status() -> dict[str, Any]:
    with _INSTALL_LOCK:
        return {
            "state": _INSTALL["state"],
            "log": list(_INSTALL["log"])[-40:],
            "started": _INSTALL["started"],
            "ended": _INSTALL["ended"],
            "returncode": _INSTALL["returncode"],
        }


def _tail(path: Path, lines: int = 40) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def start_install(config: AishaConfig) -> dict[str, Any]:
    """Kick off `python -m pip install chromadb` in the background."""
    installed, _ = chroma_status()
    with _INSTALL_LOCK:
        if installed:
            _INSTALL["state"] = "done"
        elif _INSTALL["state"] == "running":
            pass
        else:
            _INSTALL.update(state="running", log=[], started=time.time(),
                            ended=None, returncode=None)
            log_path = install_log_path(config)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                # detached: survives the request; no console window
                kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0))
            else:
                kwargs["start_new_session"] = True
            try:
                fh = log_path.open("ab")
                proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
                    [sys.executable, "-m", "pip", "install", "--upgrade",
                     "chromadb"],
                    stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    **kwargs)
                threading.Thread(target=_watch_install, args=(proc, fh, log_path),
                                 daemon=True).start()
            except OSError as exc:
                _INSTALL.update(state="failed", ended=time.time(),
                                log=[f"spawn failed: {exc}"])
    return install_status()


def _watch_install(proc: subprocess.Popen, fh: Any, log_path: Path) -> None:
    try:
        rc = proc.wait()
    except Exception as exc:  # noqa: BLE001
        rc = -1
        with _INSTALL_LOCK:
            _INSTALL["log"].append(f"wait failed: {exc}")
    finally:
        try:
            fh.close()
        except OSError:
            pass
    installed, _ = chroma_status()
    with _INSTALL_LOCK:
        _INSTALL["returncode"] = rc
        _INSTALL["ended"] = time.time()
        _INSTALL["state"] = "done" if installed and rc == 0 else "failed"
        _INSTALL["log"] = _tail(log_path)


# ---------------------------------------------------------------------------
# VectorMemory
# ---------------------------------------------------------------------------

class VectorMemory:
    """Thin, lazy wrapper over a ChromaDB persistent collection."""

    def __init__(self, config: AishaConfig):
        self.config = config
        self._client: Any = None
        self._collection: Any = None

    # -- paths -----------------------------------------------------------
    @property
    def path(self) -> Path:
        custom = getattr(self.config, "vector_path", None)
        if custom:
            p = Path(custom).expanduser()
            return p if p.is_absolute() else self.config.root / p
        return Path(self.config.data_dir) / "chroma"

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.config, "vector_enabled", False))

    # -- status ----------------------------------------------------------
    def status(self) -> dict[str, Any]:
        installed, version = chroma_status()
        out: dict[str, Any] = {
            "installed": installed,
            "version": version,
            "enabled": self.enabled,
            "path": str(self.path),
            "count": 0,
            "collections": [],
            "error": "",
        }
        if not installed:
            out["error"] = "chromadb not installed"
            return out
        try:
            col = self._get_collection()
            out["count"] = int(col.count())
            out["collections"] = [COLLECTION]
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return out

    # -- internals -------------------------------------------------------
    def _get_collection(self) -> Any:
        if self._collection is not None:
            return self._collection
        import chromadb  # noqa: PLC0415 — optional dependency
        self.path.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(path=str(self.path))
        self._collection = self._client.get_or_create_collection(
            COLLECTION, metadata={"hnsw:space": "cosine"})
        return self._collection

    @staticmethod
    def _make_id(text: str, source: str = "") -> str:
        return hashlib.sha1(f"{source}|{text}".encode("utf-8",
                                                      errors="replace")).hexdigest()[:32]

    # -- operations ------------------------------------------------------
    def add(self, text: str, source: str = "note", metadata: dict | None = None,
            kind: str = "memory") -> str | None:
        """Upsert one text snippet. Returns its id (None if unavailable)."""
        text = (text or "").strip()
        if not text:
            return None
        installed, _ = chroma_status()
        if not installed:
            return None
        doc_id = self._make_id(text, source)
        meta = {"source": source, "kind": kind, "ts": int(time.time())}
        if metadata:
            meta.update({k: str(v) for k, v in metadata.items() if v is not None})
        try:
            self._get_collection().upsert(
                ids=[doc_id], documents=[text], metadatas=[meta])
            return doc_id
        except Exception:  # noqa: BLE001 — never break the caller for memory
            return None

    def search(self, query: str, k: int = 5) -> list[dict[str, Any]]:
        """Semantic search over stored snippets."""
        query = (query or "").strip()
        if not query:
            return []
        installed, _ = chroma_status()
        if not installed:
            return []
        try:
            col = self._get_collection()
            if col.count() == 0:
                return []
            res = col.query(query_texts=[query], n_results=max(1, min(k, 50)))
        except Exception:  # noqa: BLE001
            return []
        out: list[dict[str, Any]] = []
        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        for i, doc in enumerate(docs):
            meta = metas[i] or {}
            out.append({
                "id": ids[i] if i < len(ids) else "",
                "text": doc,
                "source": meta.get("source", ""),
                "kind": meta.get("kind", ""),
                "agent": meta.get("agent", ""),
                "file": meta.get("file", ""),
                "score": round(1.0 - (dists[i] if i < len(dists) else 1.0), 4),
            })
        return out

    def ingest_file(self, path: Path, source: str = "",
                    metadata: dict | None = None, kind: str = "memory") -> bool:
        """Ingest a markdown/text file (chunked on headings if long)."""
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        if not text.strip():
            return False
        src = source or f"file:{path.name}"
        base = {"file": path.name, **(metadata or {})}
        if len(text) <= 6_000:
            return self.add(text, source=src, metadata=base, kind=kind) is not None
        # chunk long files on markdown headings / hard size
        chunks: list[str] = []
        buf: list[str] = []
        size = 0
        for line in text.splitlines():
            if line.startswith("#") and buf and size > 1_500:
                chunks.append("\n".join(buf)); buf, size = [], 0
            buf.append(line); size += len(line) + 1
            if size > 5_000:
                chunks.append("\n".join(buf)); buf, size = [], 0
        if buf:
            chunks.append("\n".join(buf))
        ok = False
        for chunk in chunks:
            if self.add(chunk, source=src, metadata=base, kind=kind):
                ok = True
        return ok

    def count(self) -> int:
        installed, _ = chroma_status()
        if not installed:
            return 0
        try:
            return int(self._get_collection().count())
        except Exception:  # noqa: BLE001
            return 0

    def clear(self) -> bool:
        installed, _ = chroma_status()
        if not installed:
            return False
        try:
            import chromadb  # noqa: PLC0415
            if self._client is None:
                self.path.mkdir(parents=True, exist_ok=True)
                self._client = chromadb.PersistentClient(path=str(self.path))
            self._client.delete_collection(COLLECTION)
            self._collection = None
            return True
        except Exception:  # noqa: BLE001
            return False
