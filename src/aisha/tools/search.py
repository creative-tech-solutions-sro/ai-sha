"""Builtin tools: glob (file finder) and grep (content search).

Pure-Python so AISHA works anywhere (no ripgrep dependency); noisy
directories are skipped for speed.
"""

from __future__ import annotations

import glob as globlib
import os
import re
from pathlib import Path

from .registry import REGISTRY

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
              "study", "dist", "build", ".mypy_cache", ".pytest_cache",
              "target", ".tox", "coverage", ".idea", ".vscode"}
_MAX_FILE_BYTES = 2 * 1024 * 1024
_TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".md", ".txt", ".toml",
             ".yaml", ".yml", ".cfg", ".ini", ".sh", ".ps1", ".bat", ".c", ".h",
             ".cpp", ".hpp", ".cs", ".go", ".rs", ".java", ".kt", ".rb", ".php",
             ".html", ".css", ".scss", ".xml", ".csv", ".sql", ".r", ".swift",
             ".vue", ".svelte", ".env", ".log", ".dockerfile", ".makefile"}


@REGISTRY.tool(
    "glob",
    "Find files by glob pattern (e.g. '**/*.py', 'src/**/*.ts'). "
    "Returns matching paths relative to the working directory.",
    {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern"},
            "path": {"type": "string", "description": "Directory to search (default: cwd)"},
            "limit": {"type": "integer", "default": 200},
        },
        "required": ["pattern"],
    },
    approval="never",
)
def glob(ctx, pattern: str, path: str | None = None, limit: int = 200) -> str:
    root = Path(path) if path else ctx.cwd
    if not root.is_absolute():
        root = ctx.cwd / root
    matches = globlib.glob(pattern, root_dir=str(root), recursive=True)
    out: list[str] = []
    for m in matches:
        rel = Path(m)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if (root / rel).is_dir():
            continue
        out.append(str(rel).replace("\\", "/"))
        if len(out) >= int(limit or 200):
            break
    if not out:
        return f"[no matches] {pattern}"
    return "\n".join(out)


@REGISTRY.tool(
    "grep",
    "Search file contents with a regular expression. Returns file:line:match "
    "lines. Use include to filter by glob (e.g. '*.py').",
    {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Regular expression"},
            "path": {"type": "string", "description": "Directory or file (default: cwd)"},
            "include": {"type": "string", "description": "Filename glob filter, e.g. '*.py'"},
            "case_sensitive": {"type": "boolean", "default": True},
            "limit": {"type": "integer", "default": 100},
        },
        "required": ["pattern"],
    },
    approval="never",
)
def grep(ctx, pattern: str, path: str | None = None, include: str | None = None,
         case_sensitive: bool = True, limit: int = 100) -> str:
    root = Path(path) if path else ctx.cwd
    if not root.is_absolute():
        root = ctx.cwd / root
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        rx = re.compile(pattern, flags)
    except re.error as exc:
        return f"[bad regex] {exc}"

    hits: list[str] = []
    limit = int(limit or 100)

    if root.is_file():
        files = [root]
        walk = None
    else:
        files = []
        walk = os.walk(root)

    def _match_file(name: str) -> bool:
        if include:
            return Path(name).match(include)
        return True

    def _scan(f: Path) -> None:
        if len(hits) >= limit:
            return
        if f.stat().st_size > _MAX_FILE_BYTES:
            return
        if f.suffix.lower() not in _TEXT_EXT and f.name.lower() not in (
                "makefile", "dockerfile", "license", "readme"):
            if include:
                pass  # user explicitly asked for this glob
            else:
                return
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                try:
                    rel = f.relative_to(root if root.is_dir() else root.parent)
                except ValueError:
                    rel = f
                hits.append(f"{str(rel).replace(chr(92), '/')}:{i}:{line.strip()[:300]}")
                if len(hits) >= limit:
                    return

    if walk:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in filenames:
                if not _match_file(name):
                    continue
                _scan(Path(dirpath) / name)
                if len(hits) >= limit:
                    break
            if len(hits) >= limit:
                break
    else:
        _scan(root)

    if not hits:
        return f"[no matches] {pattern}"
    return "\n".join(hits)
