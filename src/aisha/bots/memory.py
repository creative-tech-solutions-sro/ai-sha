"""Bot memory — isolated per bot + shared read-only workspace memory.

Policy (decided in planning):
  * each bot reads/writes its own bots/<name>/memory/*.md
  * memory/shared/*.md is readable by all bots but NEVER writable by them
    (only the user/CLI writes shared memory)
"""

from __future__ import annotations

from pathlib import Path

from ..config import AishaConfig

_PER_BOT_LIMIT = 6_000
_SHARED_LIMIT = 6_000


class MemoryManager:
    def __init__(self, config: AishaConfig):
        self.config = config

    # ------------------------------------------------------------------
    @property
    def shared_dir(self) -> Path:
        return self.config.resolve(self.config.memory_shared_dir)

    def bot_dir(self, bot: str) -> Path:
        return self.config.resolve(self.config.bots_dir) / bot / "memory"

    # ------------------------------------------------------------------
    def _read_files(self, d: Path, limit: int) -> str:
        if not d.is_dir():
            return ""
        parts: list[str] = []
        total = 0
        for f in sorted(d.glob("*.md")):
            try:
                text = f.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not text:
                continue
            block = f"## {f.stem}\n{text}"
            if total + len(block) > limit:
                block = block[: max(0, limit - total)]
                parts.append(block + "…")
                break
            parts.append(block)
            total += len(block)
        return "\n\n".join(parts)

    def shared_text(self, limit: int = _SHARED_LIMIT) -> str:
        """Read-only shared memory (all bots may read)."""
        return self._read_files(self.shared_dir, limit)

    def bot_text(self, bot: str, limit: int = _PER_BOT_LIMIT) -> str:
        return self._read_files(self.bot_dir(bot), limit)

    def combined_text(self, bot: str) -> str:
        blocks = []
        if self.config  and bot:
            own = self.bot_text(bot)
            if own:
                blocks.append(own)
        shared = self.shared_text()
        if shared:
            blocks.append("# Shared workspace memory (read-only)\n" + shared)
        return "\n\n".join(blocks)

    # ------------------------------------------------------------------
    # writes
    # ------------------------------------------------------------------
    def write_bot(self, bot: str, filename: str, content: str) -> Path:
        d = self.bot_dir(bot)
        d.mkdir(parents=True, exist_ok=True)
        name = filename if filename.endswith(".md") else f"{filename}.md"
        p = d / name
        p.write_text(content.rstrip() + "\n", encoding="utf-8")
        return p

    def append_bot(self, bot: str, filename: str, content: str) -> Path:
        d = self.bot_dir(bot)
        d.mkdir(parents=True, exist_ok=True)
        name = filename if filename.endswith(".md") else f"{filename}.md"
        p = d / name
        existing = p.read_text(encoding="utf-8") if p.is_file() else ""
        p.write_text((existing + "\n" + content.rstrip() + "\n").lstrip("\n"),
                     encoding="utf-8")
        return p

    def write_shared(self, filename: str, content: str) -> Path:
        """USER-ONLY (enforced by call sites: bots never get this method wired)."""
        d = self.shared_dir
        d.mkdir(parents=True, exist_ok=True)
        name = filename if filename.endswith(".md") else f"{filename}.md"
        p = d / name
        p.write_text(content.rstrip() + "\n", encoding="utf-8")
        return p
