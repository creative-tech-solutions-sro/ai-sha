"""Skills — SKILL.md packages compatible with agentskills.io / OpenCode Agent Skills.

Scopes (lowest → highest precedence when ids collide):
  * global   ~/.aisha/skills/ and <project>/skills/
  * bot      <project>/bots/<name>/skills/
  * project  <project>/.aisha/skills/
  * drafts   ~/.aisha/skill-drafts/ (awaiting approval — never auto-loaded)

Loading model: the *index* (id + description) rides in the stable prompt tier;
the full body loads only when the model calls skill(id).
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..config import AishaConfig

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.S)


@dataclass
class Skill:
    id: str
    name: str
    description: str
    path: Path                       # SKILL.md
    scope: str                       # global | bot | project
    body: str = ""
    version: str = ""
    tools: list[str] = field(default_factory=list)
    draft: bool = False

    def summary(self) -> str:
        return self.description or self.name


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Minimal frontmatter parser (key: value, [a, b] lists)."""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    meta: dict = {}
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if val.startswith("[") and val.endswith("]"):
            val = val[1:-1]
            meta[key] = [v.strip().strip("'\"") for v in val.split(",") if v.strip()]
        else:
            meta[key] = val.strip("'\"")
    return meta, m.group(2)


class SkillRegistry:
    def __init__(self, config: AishaConfig):
        self.config = config
        self._skills: dict[str, Skill] = {}
        self._loaded_for: str | None = None

    # ------------------------------------------------------------------
    @property
    def drafts_dir(self) -> Path:
        return self.config.home / "skill-drafts"

    def _scope_dirs(self, bot: str = "") -> list[tuple[str, Path]]:
        dirs: list[tuple[str, Path]] = [
            ("global", self.config.home / "skills"),
            ("global", self.config.resolve(self.config.skills_dir)),
            ("project", self.config.root / ".aisha" / "skills"),
        ]
        if bot:
            dirs.append(("bot", self.config.resolve(self.config.bots_dir) / bot / "skills"))
        return dirs

    def scan(self, bot: str = "", reload: bool = False) -> list[Skill]:
        if not reload and self._loaded_for == bot and self._skills:
            return list(self._skills.values())
        self._skills.clear()
        for scope, d in self._scope_dirs(bot):
            if d.is_dir():
                for skill_md in sorted(d.glob("*/SKILL.md")):
                    self._add(skill_md, scope, draft=False)
        # drafts (never enabled, but listed for approval flows)
        if self.drafts_dir.is_dir():
            for skill_md in sorted(self.drafts_dir.glob("*/SKILL.md")):
                self._add(skill_md, "draft", draft=True)
        self._loaded_for = bot
        return list(self._skills.values())

    def _add(self, skill_md: Path, scope: str, draft: bool) -> None:
        try:
            text = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        meta, body = parse_frontmatter(text)
        sid = str(meta.get("name") or skill_md.parent.name)
        self._skills[sid] = Skill(
            id=sid,
            name=str(meta.get("name") or sid),
            description=str(meta.get("description") or "").strip(),
            path=skill_md,
            scope=scope,
            body=body.strip(),
            version=str(meta.get("version") or ""),
            tools=[str(t) for t in meta.get("tools", [])] if isinstance(
                meta.get("tools"), list) else [],
            draft=draft,
        )

    # ------------------------------------------------------------------
    def get(self, skill_id: str) -> Skill | None:
        return self._skills.get(skill_id)

    def index(self, include_drafts: bool = False) -> list[tuple[str, str]]:
        return [(s.id, s.summary()) for s in self._skills.values()
                if include_drafts or not s.draft]

    def for_bot(self, bot: str, manifest: dict | None = None,
                reload: bool = False) -> list[Skill]:
        """Effective skills for a bot.

        manifest = bot.toml [skills]: {"global": [...ids], "own": [...ids]}
        - explicit lists → only listed ids (+ everything in the bot's own dir)
        - no lists       → every non-draft skill
        """
        skills = self.scan(bot=bot, reload=reload)
        own_dir_ids = set()
        bot_skills_dir = self.config.resolve(self.config.bots_dir) / bot / "skills"
        if bot_skills_dir.is_dir():
            own_dir_ids = {p.parent.name for p in bot_skills_dir.glob("*/SKILL.md")}
            # also honor name-based ids
            own_dir_ids |= {s.id for s in skills if s.scope == "bot"}

        if not manifest:
            return [s for s in skills if not s.draft]

        wanted: set[str] = set()
        for key in ("global", "own", "project"):
            vals = manifest.get(key)
            if isinstance(vals, list):
                wanted.update(str(v) for v in vals)
        return [s for s in skills
                if not s.draft and (s.id in wanted or s.scope == "bot"
                                    or s.id in own_dir_ids)]

    def index_for_bot(self, bot: str, manifest: dict | None = None) -> list[tuple[str, str]]:
        return [(s.id, s.summary()) for s in self.for_bot(bot, manifest)]

    # ------------------------------------------------------------------
    # drafts / approval flow (Hermes-style learning loop, approval-gated)
    # ------------------------------------------------------------------
    def create_draft(self, name: str, description: str, body: str,
                     bot: str = "") -> Path:
        """Bot-proposed skill → draft (inactive until approved)."""
        safe = re.sub(r"[^a-z0-9_\-]", "-", name.lower().strip()) or "skill"
        d = self.drafts_dir / safe
        d.mkdir(parents=True, exist_ok=True)
        content = (
            f"---\nname: {safe}\ndescription: {description.strip()}\n"
            f"version: 1.0\nproposed_by: {bot or 'user'}\n---\n\n"
            f"{body.strip()}\n"
        )
        (d / "SKILL.md").write_text(content, encoding="utf-8")
        self.scan(reload=True)
        return d / "SKILL.md"

    def approve(self, name: str) -> Path | None:
        """Move a draft into the shared global skills dir."""
        src = self.drafts_dir / name
        if not (src / "SKILL.md").is_file():
            return None
        dst = self.config.resolve(self.config.skills_dir) / name
        if dst.exists():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        self.scan(reload=True)
        return dst / "SKILL.md"

    def reject(self, name: str) -> bool:
        src = self.drafts_dir / name
        if src.exists():
            shutil.rmtree(src)
            self.scan(reload=True)
            return True
        return False

    def drafts(self) -> list[Skill]:
        self.scan(reload=True)
        return [s for s in self._skills.values() if s.draft]
