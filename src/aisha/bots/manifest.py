"""Bot manifests — bots/<name>/bot.toml + SOUL.md (master prompt)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_SOUL = """\
You are a specialist bot running inside the AISHA harness.
- Stay in your role; keep answers tight.
- Use tools to act, not to speculate.
- Delegate work outside your role to the right peer (bots_list shows who).
- Report failures honestly, including tool errors and denials.
"""


@dataclass
class BotConfig:
    name: str
    display: str = ""
    description: str = ""
    path: Path = Path(".")

    # master prompt
    master_prompt: str = DEFAULT_SOUL
    prompt_file: str = "SOUL.md"

    # model binding
    provider: str = ""
    model: str = ""
    fallback: list[str] = field(default_factory=list)

    # skills manifest: {"global": [...], "own": [...]} (None → all)
    skills: dict | None = None

    # tool ACL
    tools_allow: list[str] | None = None
    tools_deny: list[str] | None = None

    # memory
    memory_scope: str = "bot"          # bot | shared

    # messaging / delegation
    allow_from: list[str] = field(default_factory=list)   # empty = anyone
    allow_delegation: bool = True
    max_hops: int = 4
    max_parallel: int = 3

    # provenance: "" = local, "harness:<id>" = synced from an external harness
    source: str = ""

    enabled: bool = True

    # ------------------------------------------------------------------
    @property
    def model_ref(self) -> str | None:
        if self.provider and self.model:
            return f"{self.provider}:{self.model}"
        return self.model or None


def load_bot(bot_dir: Path) -> BotConfig | None:
    toml_path = bot_dir / "bot.toml"
    if not toml_path.is_file():
        return None
    with toml_path.open("rb") as fh:
        data = tomllib.load(fh)

    b = data.get("bot", {})
    m = data.get("model", {})
    s = data.get("skills", {})
    t = data.get("tools", {})
    mem = data.get("memory", {})
    msg = data.get("messaging", {})

    name = str(b.get("name") or bot_dir.name)
    cfg = BotConfig(
        name=name,
        display=str(b.get("display") or name),
        description=str(b.get("description") or ""),
        path=bot_dir,
        prompt_file=str(b.get("master_prompt") or "SOUL.md"),
        provider=str(m.get("provider") or ""),
        model=str(m.get("model") or ""),
        fallback=[str(x) for x in m.get("fallback", []) or []],
        skills=(dict(s) if s else None),
        tools_allow=[str(x) for x in t.get("allow")] if t.get("allow") else None,
        tools_deny=[str(x) for x in t.get("deny")] if t.get("deny") else None,
        memory_scope=str(mem.get("scope") or "bot"),
        allow_from=[str(x) for x in msg.get("allow_from", []) or []],
        allow_delegation=bool(msg.get("allow_delegation", True)),
        max_hops=int(msg.get("max_hops", 4)),
        max_parallel=int(msg.get("max_parallel", 3)),
        source=str(b.get("source") or ""),
        enabled=bool(b.get("enabled", True)),
    )

    # load master prompt file
    prompt_path = bot_dir / cfg.prompt_file
    if prompt_path.is_file():
        try:
            cfg.master_prompt = prompt_path.read_text(encoding="utf-8",
                                                      errors="replace").strip()
        except OSError:
            pass
    return cfg


def load_bots(bots_dir: Path) -> dict[str, BotConfig]:
    out: dict[str, BotConfig] = {}
    if not bots_dir.is_dir():
        return out
    for child in sorted(bots_dir.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        cfg = load_bot(child)
        if cfg and cfg.enabled:
            out[cfg.name] = cfg
    return out
