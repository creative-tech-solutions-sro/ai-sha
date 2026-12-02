"""External harness discovery & sync (Hermes, OpenCode, …).

A "harness" here is another agent runtime on disk (e.g. a Hermes install)
that keeps its agents as directories with a soul/prompt file, a skills/
folder and a memory/ folder. This module:

  * auto-detects common install locations
  * validates a user-supplied root
  * discovers agents (SOUL.md / AGENT.md / PROMPT.md layouts)
  * syncs harness agent memory into ChromaDB (vector_memory)
  * imports harness agents as AISHA bots (soul + skills + memory copied)

Discovery is deliberately forgiving: layouts differ between harnesses, so
we probe several container dirs and soul filenames and take what matches.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

# container directories that may hold one subdir per agent
_CONTAINERS = ("agents", "bots", "personas", "characters", "crew")
# soul/prompt filenames probed inside an agent dir
_SOUL_NAMES = ("SOUL.md", "soul.md", "AGENT.md", "agent.md",
               "PROMPT.md", "prompt.md", "IDENTITY.md")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")

# per-harness auto-detect candidate roots (in probe order)
_AUTO_CANDIDATES: dict[str, list[str]] = {
    "hermes": [
        "$HERMES_HOME",
        "~/.hermes",
        "~/.hermes-agent",
        "~/.config/hermes",
        "~/hermes",
        "~/Hermes",
        "~/.local/share/hermes",
    ],
    "odysseus": [
        "$ODYSSEUS_HOME",
        "~/.odysseus",
        "~/.config/odysseus",
    ],
    "opencode": [
        "$OPENCODE_HOME",
        "~/.opencode",
        "~/.config/opencode",
    ],
}


def _expand(spec: str) -> Path | None:
    if spec.startswith("$"):
        import os
        val = os.environ.get(spec[1:])
        return Path(val).expanduser() if val else None
    try:
        return Path(spec).expanduser()
    except (OSError, ValueError):
        return None


def auto_detect(harness_id: str) -> Path | None:
    """Return the first existing candidate root for a harness id."""
    for spec in _AUTO_CANDIDATES.get(harness_id, []):
        p = _expand(spec)
        if p and p.is_dir() and discover_agents(p):
            return p
    # unknown harness: probe generic home dirs
    for spec in (f"~/.{harness_id}", f"~/.config/{harness_id}"):
        p = _expand(spec)
        if p and p.is_dir() and discover_agents(p):
            return p
    return None


def validate_root(root: Path) -> dict[str, Any]:
    """Cheap validity probe for a user-supplied harness root."""
    root = Path(root).expanduser()
    if not root.is_dir():
        return {"ok": False, "error": f"not a directory: {root}"}
    agents = discover_agents(root)
    if not agents:
        return {"ok": False,
                "error": "no agents found (looked for */SOUL.md under "
                         + ", ".join(_CONTAINERS) + ")"}
    return {"ok": True, "path": str(root), "agents": len(agents)}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _soul_of(agent_dir: Path) -> Path | None:
    for name in _SOUL_NAMES:
        cand = agent_dir / name
        if cand.is_file():
            return cand
    return None


def _skill_names(agent_dir: Path) -> list[str]:
    out: list[str] = []
    skills = agent_dir / "skills"
    if skills.is_dir():
        for child in sorted(skills.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                out.append(child.name)
            elif child.is_file() and child.suffix == ".md":
                out.append(child.stem)
    return out


def _memory_files(agent_dir: Path) -> list[Path]:
    mem = agent_dir / "memory"
    if not mem.is_dir():
        return []
    return sorted(p for p in mem.rglob("*")
                  if p.is_file() and p.suffix.lower() in (".md", ".txt"))


def discover_agents(root: Path) -> list[dict[str, Any]]:
    """Find agent dirs (soul + skills + memory) under a harness root."""
    root = Path(root).expanduser()
    if not root.is_dir():
        return []
    found: dict[str, dict[str, Any]] = {}
    for container in _CONTAINERS:
        base = root / container
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            soul = _soul_of(child)
            if soul is None:
                continue
            text = _read_text(soul)
            found[child.name.lower()] = {
                "name": child.name,
                "path": str(child),
                "soul_file": soul.name,
                "soul": text,
                "description": _first_line(text),
                "skills": _skill_names(child),
                "memory_files": [p.name for p in _memory_files(child)],
                "memory_paths": [str(p) for p in _memory_files(child)],
            }
    # flat layout: root itself is one agent (soul at top level)
    if not found:
        soul = _soul_of(root)
        if soul is not None:
            text = _read_text(soul)
            found[root.name.lower()] = {
                "name": root.name,
                "path": str(root),
                "soul_file": soul.name,
                "soul": text,
                "description": _first_line(text),
                "skills": _skill_names(root),
                "memory_files": [p.name for p in _memory_files(root)],
                "memory_paths": [str(p) for p in _memory_files(root)],
            }
    return [found[k] for k in sorted(found)]


def _first_line(text: str) -> str:
    """First *descriptive* line: skip headings, fall back to any line."""
    fallback = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if not fallback:
            fallback = line.lstrip("#").strip()
        if not line.startswith("#"):
            return line[:160]
    return fallback[:160]


# ---------------------------------------------------------------------------
# memory sync → ChromaDB
# ---------------------------------------------------------------------------

def sync_memory(vm: Any, roots: dict[str, str]) -> dict[str, Any]:
    """Ingest every agent memory file under the given harness roots.

    vm      VectorMemory instance (must be installed/enabled by caller)
    roots   {harness_id: root_path}
    Returns {added, skipped, sources, errors}.
    """
    added = skipped = 0
    sources: list[str] = []
    errors: list[str] = []
    for hid, root_spec in roots.items():
        root = Path(str(root_spec)).expanduser()
        if not root.is_dir():
            errors.append(f"{hid}: missing root {root}")
            continue
        agents = discover_agents(root)
        if not agents:
            errors.append(f"{hid}: no agents found under {root}")
            continue
        for agent in agents:
            for fp in agent.get("memory_paths", []):
                p = Path(fp)
                if vm.ingest_file(p, source=f"harness:{hid}",
                                  metadata={"agent": agent["name"],
                                            "harness": hid},
                                  kind="harness_memory"):
                    added += 1
                    if f"harness:{hid}" not in sources:
                        sources.append(f"harness:{hid}")
                else:
                    skipped += 1
    return {"added": added, "skipped": skipped,
            "sources": sources, "errors": errors}


def sync_all(vm: Any, config: Any, bot_names: Any = (),
             ) -> dict[str, Any]:
    """Sync AISHA's own memory + every connected harness into ChromaDB.

    Shared by the web UI (POST /api/memory/sync) and the CLI
    (`aisha memory vector sync`). Returns {added, skipped, sources,
    errors, total, harness}.
    """
    added = skipped = 0
    sources: list[str] = []
    errors: list[str] = []

    shared = config.resolve(config.memory_shared_dir)
    folders: list[tuple[Path, str]] = [(shared, "aisha:shared")]
    bots_dir = config.resolve(config.bots_dir)
    folders += [(bots_dir / b / "memory", f"aisha:bot:{b}")
                for b in bot_names]
    for folder, src in folders:
        if not folder.is_dir():
            continue
        for f in sorted(folder.rglob("*.md")):
            if vm.ingest_file(f, source=src, kind="aisha_memory"):
                added += 1
                if src not in sources:
                    sources.append(src)
            else:
                skipped += 1

    roots = {k: v for k, v in (getattr(config, "harness", {}) or {}).items()
             if str(v).strip()}
    if roots:
        res = sync_memory(vm, roots)
        added += int(res["added"])
        skipped += int(res["skipped"])
        sources.extend(s for s in res["sources"] if s not in sources)
        errors.extend(res["errors"])

    return {"added": added, "skipped": skipped, "sources": sources,
            "errors": errors, "total": vm.count(), "harness": list(roots)}


def copy_agent_to_bot(agent: dict[str, Any], bots_dir: Path,
                      harness_id: str) -> dict[str, Any]:
    """Import one harness agent as an AISHA bot directory.

    Copies SOUL.md, skills/ and memory/. Existing bots are left untouched
    unless they were previously synced from the same harness.
    Returns {ok, name, created, path, error}.
    """
    raw = str(agent.get("name") or "").strip().lower()
    name = re.sub(r"[^a-z0-9_-]", "-", raw)[:30].strip("-_")
    if not _NAME_RE.match(name):
        return {"ok": False, "name": raw, "created": False,
                "error": f"invalid agent name '{agent.get('name')}'"}
    target = bots_dir / name
    src = Path(str(agent.get("path") or ""))
    if target.exists():
        existing_toml = target / "bot.toml"
        already = False
        if existing_toml.is_file():
            already = f'harness:{harness_id}' in _read_text(existing_toml)
        if not already:
            return {"ok": False, "name": name, "created": False,
                    "error": "bot already exists"}
        # re-sync: refresh soul + skills + memory below
    target.mkdir(parents=True, exist_ok=True)

    # soul
    soul_name = str(agent.get("soul_file") or "SOUL.md")
    soul_text = str(agent.get("soul") or "")
    (target / soul_name).write_text(
        (soul_text.rstrip() + "\n") if soul_text else "", encoding="utf-8")

    # bot.toml (mark provenance so we can badge + re-sync later)
    toml_path = target / "bot.toml"
    if toml_path.is_file():
        toml_text = _read_text(toml_path)
    else:
        toml_text = ""
    if "[bot]" not in toml_text:
        toml_text = (toml_text + "\n" if toml_text else "") + \
            f'[bot]\nname = "{name}"\ndisplay = "{name}"\n' \
            f'source = "harness:{harness_id}"\n' \
            f'master_prompt = "{soul_name}"\n'
    elif 'source = "harness:' not in toml_text:
        toml_text = toml_text.replace(
            "[bot]", f'[bot]\nsource = "harness:{harness_id}"', 1)
    toml_path.write_text(toml_text, encoding="utf-8")

    # skills
    skills_src = src / "skills" if src.is_dir() else None
    copied_skills = 0
    if skills_src and skills_src.is_dir():
        for child in sorted(skills_src.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                dst = target / "skills" / child.name
                shutil.copytree(child, dst, dirs_exist_ok=True)
                copied_skills += 1
            elif child.is_file() and child.suffix == ".md":
                dst = target / "skills" / child.stem
                dst.mkdir(parents=True, exist_ok=True)
                shutil.copy2(child, dst / "SKILL.md")
                copied_skills += 1

    # memory
    copied_mem = 0
    for fp in agent.get("memory_paths", []):
        p = Path(fp)
        if p.is_file():
            dst = target / "memory" / p.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
            copied_mem += 1

    return {"ok": True, "name": name, "created": True, "path": str(target),
            "skills": copied_skills, "memory": copied_mem, "error": ""}
