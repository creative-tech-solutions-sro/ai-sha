"""Workspace ingestion & context management (Phase 1).

Responsibilities:
  * index_workspace()        — parse repo tree, honor .gitignore, build an
                               AST/symbol graph + project-spec index
  * retrieve_relevant_context() — hybrid lexical/structural context packing
                               inside a strict token budget
  * estimate_and_enforce_budget() — session-level token/cost/step governor
                               with active compaction

All functions are side-effect free (read-only on disk) unless a budget
enforcement action explicitly rewrites the conversation window.
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Symbol:
    """A symbol extracted from source (function, class, const, import)."""
    kind: str              # "function" | "class" | "constant" | "import" | "symbol"
    name: str
    file: str              # relative path from root
    line: int              # 1-based
    signature: str = ""    # e.g. "def foo(x: int) -> str:"
    docstring: str = ""
    size: int = 0          # bytes of the defining node


@dataclass(frozen=True)
class FileEntry:
    """A single indexed file."""
    path: str              # relative path from root
    kind: str              # "python" | "markdown" | "text" | "json" | "toml" | "binary"
    size: int
    mtime: float
    symbols: list[Symbol] = field(default_factory=list)
    preview: str = ""      # first ~200 chars (text files only)
    sha: str = ""          # sha256 of content


@dataclass
class WorkspaceIndex:
    """Snapshot of a repository tree at a point in time."""
    root: Path
    files: dict[str, FileEntry] = field(default_factory=dict)
    symbols: list[Symbol] = field(default_factory=list)
    specs: dict[str, str] = field(default_factory=dict)   # name -> content
    ignore_patterns: list[str] = field(default_factory=list)
    indexed_at: float = 0.0

    def symbol_index(self) -> dict[str, list[Symbol]]:
        """Group symbols by name for fast lookup."""
        out: dict[str, list[Symbol]] = {}
        for s in self.symbols:
            out.setdefault(s.name, []).append(s)
        return out

    def files_by_kind(self, kind: str) -> list[FileEntry]:
        return [f for f in self.files.values() if f.kind == kind]


# ---------------------------------------------------------------------------
# Ignore rules (.gitignore + defaults)
# ---------------------------------------------------------------------------

_DEFAULT_IGNORE = [
    ".git/", ".github/", ".hg/", ".svn/",
    "__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/",
    ".venv/", "venv/", ".env", "node_modules/",
    "dist/", "build/", "*.egg-info/", ".DS_Store",
    ".aisha/checkpoints/",   # AISHA rollback snapshots
]


def _load_ignore_rules(root: Path) -> list[str]:
    patterns = list(_DEFAULT_IGNORE)
    gi = root / ".gitignore"
    if gi.is_file():
        try:
            for line in gi.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                patterns.append(line if line.endswith("/") else line + "/")
        except OSError:
            pass
    return patterns


def _is_ignored(rel: str, patterns: list[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, pat.rstrip("/")):
            return True
        # directory-prefix match
        if pat.endswith("/") and (rel.startswith(pat) or rel.startswith(pat.rstrip("/") + "/")):
            return True
    return False


# ---------------------------------------------------------------------------
# Symbol extraction (Python AST + lightweight text heuristics)
# ---------------------------------------------------------------------------

_PY_SYMBOL_KINDS = {
    ast.FunctionDef: "function",
    ast.AsyncFunctionDef: "function",
    ast.ClassDef: "class",
    ast.Assign: "constant",
    ast.Import: "import",
    ast.ImportFrom: "import",
}


def _extract_python_symbols(rel: str, source: str) -> list[Symbol]:
    symbols: list[Symbol] = []
    try:
        tree = ast.parse(source, filename=rel)
    except (SyntaxError, RecursionError, ValueError):
        return symbols
    for node in ast.walk(tree):
        kind = _PY_SYMBOL_KINDS.get(type(node))
        if kind is None:
            continue
        lineno = getattr(node, "lineno", 0)
        col = getattr(node, "col_offset", 0)
        # slice the defining line for a signature-ish preview
        lines = source.splitlines()
        sig = ""
        if 1 <= lineno <= len(lines):
            sig = lines[lineno - 1].strip()
            if len(sig) > 120:
                sig = sig[:117] + "..."
        name = ""
        if kind == "import":
            if isinstance(node, ast.Import):
                name = ", ".join(a.name for a in node.names)
            else:
                name = node.module or ""
        else:
            name = getattr(node, "name", "")
        doc = ""
        if kind in ("function", "class"):
            doc = ast.get_docstring(node) or ""
            if len(doc) > 300:
                doc = doc[:297] + "..."
        size = 0
        end = getattr(node, "end_lineno", lineno)
        if end >= lineno:
            size = sum(len(l) + 1 for l in lines[lineno - 1:end])
        symbols.append(Symbol(
            kind=kind, name=name, file=rel, line=lineno,
            signature=sig, docstring=doc, size=size,
        ))
    return symbols


def _classify_file(rel: str) -> str:
    suf = Path(rel).suffix.lower()
    if suf == ".py":
        return "python"
    if suf in (".md", ".rst", ".txt"):
        return "markdown"
    if suf == ".json":
        return "json"
    if suf == ".toml":
        return "toml"
    if suf in (".yaml", ".yml"):
        return "yaml"
    if suf in (".ts", ".tsx", ".js", ".jsx"):
        return "typescript"
    if suf in (".html", ".css"):
        return "web"
    return "text"


_PROJECT_SPECS = ("AGENTS.md", "CLAUDE.md", "SOUL.md", "AISHA.md",
                  "README.md", "CLAUDE.md", "aisha.toml", "pyproject.toml")


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8000]


# ---------------------------------------------------------------------------
# index_workspace
# ---------------------------------------------------------------------------


def index_workspace(root_path: str | Path,
                    ignore_rules: list[str] | None = None) -> WorkspaceIndex:
    """Parse a repository tree into a :class:`WorkspaceIndex`.

    Honors ``.gitignore`` plus built-in defaults. Extracts Python AST symbols
    and indexes project spec files (AGENTS.md, CLAUDE.md, SOUL.md, …).
    """
    root = Path(root_path).resolve()
    patterns = ignore_rules if ignore_rules is not None else _load_ignore_rules(root)

    files: dict[str, FileEntry] = {}
    symbols: list[Symbol] = []
    specs: dict[str, str] = {}

    for p in sorted(root.rglob("*")):
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:
            continue
        if _is_ignored(rel, patterns):
            continue
        if not p.is_file():
            continue
        try:
            stat = p.stat()
            data = p.read_bytes()
        except OSError:
            continue
        size = len(data)
        if _looks_binary(data):
            kind = "binary"
            preview = ""
            sha = hashlib.sha256(data).hexdigest()
            files[rel] = FileEntry(rel, kind, size, stat.st_mtime,
                                   [], preview, sha)
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", errors="replace")
        kind = _classify_file(rel)
        file_symbols: list[Symbol] = []
        if kind == "python":
            file_symbols = _extract_python_symbols(rel, text)
            symbols.extend(file_symbols)
        preview = ""
        first_lines = text.splitlines()[:5]
        preview = " | ".join(l.strip() for l in first_lines if l.strip())
        if len(preview) > 200:
            preview = preview[:197] + "..."
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        files[rel] = FileEntry(rel, kind, size, stat.st_mtime,
                               file_symbols, preview, sha)

        if rel.split("/")[-1] in _PROJECT_SPECS:
            specs[rel] = text

    return WorkspaceIndex(
        root=root, files=files, symbols=symbols, specs=specs,
        ignore_patterns=patterns, indexed_at=time.time(),
    )


# ---------------------------------------------------------------------------
# Context retrieval
# ---------------------------------------------------------------------------


_TOKEN_ESTIMATE = lambda s: max(1, len(s) // 4)   # rough chars/4


def _score_lexical(query: str, text: str) -> float:
    """Simple TF/IDF-ish keyword overlap score (0..1)."""
    q_terms = {t for t in re.findall(r"[A-Za-z0-9_]+", query.lower()) if len(t) > 2}
    if not q_terms:
        return 0.0
    t_terms = re.findall(r"[A-Za-z0-9_]+", text.lower())
    if not t_terms:
        return 0.0
    hits = sum(1 for t in q_terms if t in t_terms)
    return hits / len(q_terms)


def _score_symbol(query: str, symbols: list[Symbol]) -> float:
    q_terms = {t for t in re.findall(r"[A-Za-z0-9_]+", query.lower()) if len(t) > 2}
    score = 0.0
    for s in symbols:
        blob = f"{s.name} {s.signature} {s.docstring}".lower()
        for t in q_terms:
            if t in blob:
                score += 1.0
    return min(score / max(len(q_terms), 1), 1.0)


def _rank_files(index: WorkspaceIndex, query: str) -> list[tuple[float, str]]:
    """Rank files by lexical relevance to the query."""
    ranked: list[tuple[float, str]] = []
    for rel, fe in index.files.items():
        if fe.kind == "binary":
            continue
        score = 0.0
        # spec files get a boost
        if rel.split("/")[-1] in _PROJECT_SPECS:
            score += 0.5
        score += _score_lexical(query, fe.preview)
        score += _score_symbol(query, fe.symbols) * 0.3
        if score > 0:
            ranked.append((score, rel))
    ranked.sort(key=lambda x: x[0], reverse=True)
    return ranked


@dataclass
class ContextPack:
    """A budget-bounded context package ready for the prompt builder."""
    sections: list[tuple[str, str]] = field(default_factory=list)  # (header, body)
    total_est_tokens: int = 0
    files_used: list[str] = field(default_factory=list)
    symbols_used: list[str] = field(default_factory=list)
    truncated: bool = False


def _add_section(pack: ContextPack, header: str, body: str,
                 budget: int) -> bool:
    """Append a section if it fits the remaining budget. Returns True if added."""
    est = _TOKEN_ESTIMATE(header) + _TOKEN_ESTIMATE(body)
    if pack.total_est_tokens + est > budget:
        return False
    pack.sections.append((header, body))
    pack.total_est_tokens += est
    return True


def retrieve_relevant_context(query: str, index: WorkspaceIndex,
                              token_budget: int = 8000,
                              strategy: str = "hybrid") -> ContextPack:
    """Pack the most relevant context into ``token_budget`` estimated tokens.

    Strategy ``hybrid``: spec files first, then top-ranked source files by
    lexical + symbol score, each trimmed to fit. ``symbols_only`` returns only
    symbol signatures/docstrings. ``specs_only`` returns only project specs.
    """
    pack = ContextPack()
    budget = max(500, int(token_budget))

    if strategy in ("hybrid", "specs_only"):
        # Project specs first — small, high-signal
        for name in sorted(index.specs):
            body = index.specs[name]
            if not _add_section(pack, f"# {name}", body, budget):
                pack.truncated = True
                break
            pack.files_used.append(name)

    if strategy in ("hybrid", "symbols_only"):
        sym_index = index.symbol_index()
        # match symbols whose name/signature contains query terms
        q_terms = {t for t in re.findall(r"[A-Za-z0-9_]+", query.lower()) if len(t) > 2}
        matched: list[Symbol] = []
        seen: set[str] = set()
        for s in index.symbols:
            key = f"{s.file}:{s.line}:{s.name}"
            if key in seen:
                continue
            blob = f"{s.name} {s.signature}".lower()
            if q_terms and not any(t in blob for t in q_terms):
                continue
            seen.add(key)
            matched.append(s)
        matched.sort(key=lambda s: (s.file, s.line))
        for s in matched:
            body = f"{s.signature}\n{s.docstring}" if s.docstring else s.signature
            if not _add_section(pack, f"## {s.file}:{s.line} [{s.kind}] {s.name}", body, budget):
                pack.truncated = True
                break
            pack.symbols_used.append(key)

    if strategy == "hybrid":
        # Fill remaining budget with top-ranked source files
        for score, rel in _rank_files(index, query):
            if rel in pack.files_used:
                continue
            fe = index.files[rel]
            body = fe.preview or ""
            if not body:
                continue
            if not _add_section(pack, f"# {rel}", body, budget):
                pack.truncated = True
                break
            pack.files_used.append(rel)

    return pack


# ---------------------------------------------------------------------------
# Budget enforcement (session-level governor)
# ---------------------------------------------------------------------------


@dataclass
class Budget:
    session_id: str
    max_tokens: int
    max_cost_usd: float
    max_steps: int
    used_tokens: int = 0
    used_cost_usd: float = 0.0
    steps: int = 0
    compacted_at: float | None = None


class BudgetEnforcer:
    """Tracks token/cost/step usage and triggers compaction when near limits."""

    def __init__(self, session_id: str, max_tokens: int = 64_000,
                 max_cost_usd: float = 0.0, max_steps: int = 40,
                 compaction_threshold: float = 0.80):
        self.budget = Budget(session_id, max_tokens, max_cost_usd, max_steps)
        self.compaction_threshold = compaction_threshold
        self._history: list[dict[str, Any]] = []

    def record(self, *, tokens_in: int = 0, tokens_out: int = 0,
               cost_usd: float = 0.0, step: bool = True) -> dict[str, Any]:
        """Record usage; returns a status dict with ``ok`` and ``action``."""
        self.budget.used_tokens += tokens_in + tokens_out
        self.budget.used_cost_usd += cost_usd
        if step:
            self.budget.steps += 1
        status = self.status()
        self._history.append({**status, "ts": time.time()})
        return status

    def status(self) -> dict[str, Any]:
        b = self.budget
        token_pct = b.used_tokens / b.max_tokens if b.max_tokens else 0.0
        cost_pct = b.used_cost_usd / b.max_cost_usd if b.max_cost_usd else 0.0
        step_pct = b.steps / b.max_steps if b.max_steps else 0.0
        near = max(token_pct, cost_pct, step_pct)
        return {
            "session_id": b.session_id,
            "tokens": {"used": b.used_tokens, "max": b.max_tokens, "pct": round(token_pct, 3)},
            "cost_usd": {"used": round(b.used_cost_usd, 4), "max": b.max_cost_usd, "pct": round(cost_pct, 3)},
            "steps": {"used": b.steps, "max": b.max_steps, "pct": round(step_pct, 3)},
            "near_limit": near >= self.compaction_threshold,
            "exceeded": near >= 1.0,
            "compacted_at": b.compacted_at,
        }

    def should_compact(self) -> bool:
        return self.status()["near_limit"]

    def exceed(self) -> bool:
        return self.status()["exceeded"]

    def mark_compacted(self) -> None:
        self.budget.compacted_at = time.time()

    def remaining_tokens(self) -> int:
        return max(0, self.budget.max_tokens - self.budget.used_tokens)
