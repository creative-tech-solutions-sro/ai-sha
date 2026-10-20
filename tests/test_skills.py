"""Skill loader: frontmatter parsing, scopes, index, and approval-gated drafts."""

from __future__ import annotations

from pathlib import Path

from aisha.skills.loader import SkillRegistry, parse_frontmatter


def _write_skill(root: Path, sid: str, desc: str, body: str = "Do the thing.",
                 tools: str | None = None) -> Path:
    d = root / sid
    d.mkdir(parents=True, exist_ok=True)
    tools_line = f"tools: [{tools}]\n" if tools else ""
    (d / "SKILL.md").write_text(
        f"---\nname: {sid}\ndescription: {desc}\n{tools_line}---\n\n{body}\n",
        encoding="utf-8",
    )
    return d / "SKILL.md"


def test_parse_frontmatter_scalars_and_lists():
    meta, body = parse_frontmatter(
        "---\nname: web-research\ndescription: Do research.\ntools: [a, b]\n---\n\nBody here.")
    assert meta["name"] == "web-research"
    assert meta["description"] == "Do research."
    assert meta["tools"] == ["a", "b"]
    assert body.strip() == "Body here."


def test_parse_frontmatter_no_fence_returns_whole():
    meta, body = parse_frontmatter("just some text")
    assert meta == {}
    assert body == "just some text"


def test_scan_finds_global_skills(cfg):
    _write_skill(cfg.resolve(cfg.skills_dir), "web-research", "Research topics.")
    reg = SkillRegistry(cfg)
    skills = reg.scan()
    ids = [s.id for s in skills]
    assert "web-research" in ids
    assert reg.get("web-research").scope == "global"


def test_index_excludes_drafts(cfg):
    _write_skill(cfg.resolve(cfg.skills_dir), "web-research", "Research.")
    reg = SkillRegistry(cfg)
    reg.scan()
    reg.create_draft("new-skill", "A proposed skill.", "Steps.", bot="coder")
    ids = [sid for sid, _ in reg.index()]
    assert "web-research" in ids
    assert "new-skill" not in ids          # draft not active
    assert any(s.id == "new-skill" for s in reg.drafts())


def test_for_bot_respects_manifest_allowlist(cfg):
    _write_skill(cfg.resolve(cfg.skills_dir), "web-research", "Research.")
    _write_skill(cfg.resolve(cfg.skills_dir), "code-review", "Review code.")
    reg = SkillRegistry(cfg)
    reg.scan()
    # manifest lists only web-research
    skills = reg.for_bot("coder", {"global": ["web-research"], "own": []})
    ids = [s.id for s in skills]
    assert ids == ["web-research"]
    # no manifest → everything
    all_ids = [s.id for s in reg.for_bot("coder", None)]
    assert set(all_ids) >= {"web-research", "code-review"}


def test_bot_local_skills_included(cfg):
    _write_skill(cfg.resolve(cfg.skills_dir), "web-research", "Research.")
    bot_dir = cfg.resolve(cfg.bots_dir) / "coder"
    _write_skill(bot_dir / "skills", "py-expert", "Python idioms.")
    reg = SkillRegistry(cfg)
    reg.scan()
    skills = reg.for_bot("coder", {"global": ["web-research"], "own": []})
    ids = [s.id for s in skills]
    # bot-local skill always included even though not in allowlist
    assert "py-expert" in ids


def test_draft_approval_flow(cfg):
    reg = SkillRegistry(cfg)
    reg.scan()
    reg.create_draft("release-notes", "Write release notes.", "Ask the user.",
                     bot="coordinator")
    assert any(s.id == "release-notes" for s in reg.drafts())
    approved = reg.approve("release-notes")
    assert approved is not None and approved.exists()
    # now active (not a draft)
    reg.scan(reload=True)
    assert any(s.id == "release-notes" for s in reg.scan())
    assert not any(s.id == "release-notes" for s in reg.drafts())


def test_draft_reject(cfg):
    reg = SkillRegistry(cfg)
    reg.scan()
    reg.create_draft("bad-idea", "Nope.", "Do bad things.", bot="coder")
    assert reg.reject("bad-idea") is True
    assert not any(s.id == "bad-idea" for s in reg.drafts())
    assert reg.reject("never-existed") is False


def test_seeded_web_research_skill_loads():
    """The skill shipped in the repo must parse cleanly."""
    repo_skill = Path(__file__).resolve().parents[1] / "skills" / "web-research" / "SKILL.md"
    text = repo_skill.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    assert meta["name"] == "web-research"
    assert "Output format" in body
    assert meta["description"]
