"""Builtin tools: file read / write / edit."""

from __future__ import annotations

from pathlib import Path

from .registry import REGISTRY


def _resolve(ctx, path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = ctx.cwd / p
    return p


def _checkpoint(ctx, p: Path, tool: str) -> None:
    """Snapshot the file before a write (best effort — never blocks the tool)."""
    store = ctx.extra.get("checkpoints")
    if store is None:
        return
    try:
        store.snapshot([p], reason=f"before {tool}")
    except Exception:  # noqa: BLE001 — checkpoints must not break writes
        pass


@REGISTRY.tool(
    "read_file",
    "Read a text file. Returns content with 1-based line numbers.",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path (absolute or relative)"},
            "offset": {"type": "integer", "description": "First line to read (1-based)", "default": 1},
            "limit": {"type": "integer", "description": "Max lines to return", "default": 2000},
        },
        "required": ["path"],
    },
    approval="never",
)
def read_file(ctx, path: str, offset: int = 1, limit: int = 2000) -> str:
    p = _resolve(ctx, path)
    if not p.is_file():
        return f"[not found] {p}"
    text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = max(1, int(offset or 1)) - 1
    end = start + max(1, int(limit or 2000))
    window = lines[start:end]
    numbered = [f"{start + i + 1:>6}\t{line}" for i, line in enumerate(window)]
    header = f"# {p} ({len(lines)} lines total"
    if end < len(lines):
        header += f", showing {start + 1}-{start + len(window)}"
    header += ")"
    return header + "\n" + "\n".join(numbered)


@REGISTRY.tool(
    "write_file",
    "Create or overwrite a text file with the given content.",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path"},
            "content": {"type": "string", "description": "Full file content"},
        },
        "required": ["path", "content"],
    },
    approval="dangerous",
)
def write_file(ctx, path: str, content: str) -> str:
    p = _resolve(ctx, path)
    _checkpoint(ctx, p, "write_file")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {p}"


@REGISTRY.tool(
    "edit_file",
    "Replace an exact string in a file. Fails if old_string is not found or "
    "matches more than once (unless replace_all).",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path"},
            "old_string": {"type": "string", "description": "Exact text to replace"},
            "new_string": {"type": "string", "description": "Replacement text"},
            "replace_all": {"type": "boolean", "default": False,
                            "description": "Replace every occurrence"},
        },
        "required": ["path", "old_string", "new_string"],
    },
    approval="dangerous",
)
def edit_file(ctx, path: str, old_string: str, new_string: str,
              replace_all: bool = False) -> str:
    p = _resolve(ctx, path)
    if not p.is_file():
        return f"[not found] {p}"
    text = p.read_text(encoding="utf-8", errors="replace")
    count = text.count(old_string)
    if count == 0:
        return "[no match] old_string not present in file"
    if count > 1 and not replace_all:
        return f"[ambiguous] old_string matches {count} times; add more context or set replace_all"
    new_text = text.replace(old_string, new_string) if replace_all \
        else text.replace(old_string, new_string, 1)
    _checkpoint(ctx, p, "edit_file")
    p.write_text(new_text, encoding="utf-8")
    n = count if replace_all else 1
    return f"replaced {n} occurrence(s) in {p}"
