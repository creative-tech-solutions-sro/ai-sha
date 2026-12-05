"""AISHA configuration.

Precedence (low → high):
  1. built-in defaults
  2. user config     ~/.aisha/aisha.toml      (or $AISHA_HOME/aisha.toml)
  3. project config  ./aisha.toml
  4. environment     AISHA_* variables and provider API keys (via catalog)
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class ProviderConfig:
    """Per-provider overrides (usually just whether it's enabled)."""

    id: str
    enabled: bool = True
    base_url: str | None = None
    api_key: str | None = None  # prefer api_key_env in catalog.json
    default_model: str | None = None


@dataclass
class BackboneConfig:
    id: str
    enabled: bool = True
    command: list[str] = field(default_factory=list)
    url: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class ApprovalConfig:
    """Tool approval policy: 'always' | 'never' | 'dangerous'."""

    mode: str = "dangerous"


@dataclass
class AishaConfig:
    root: Path                       # project root (where aisha.toml lives)
    home: Path                       # ~/.aisha — global data/config
    data_dir: Path                   # sqlite + runtime data

    # core
    default_provider: str = "nvidia_nim"
    default_model: str = "nvidia/nemotron-3-ultra-550b-a55b"
    max_iterations: int = 40
    context_window: int = 64_000
    compression_threshold: float = 0.80
    fallback: list[str] = field(default_factory=list)  # failover model refs
    # global master prompt — when set, overrides the built-in identity
    # (DEFAULT_IDENTITY) and every bot's SOUL.md for all runs
    master_prompt: str = ""

    # paths
    bots_dir: Path = Path("bots")
    skills_dir: Path = Path("skills")
    memory_shared_dir: Path = Path("memory/shared")

    # behavior
    approval: ApprovalConfig = field(default_factory=ApprovalConfig)
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    backbones: dict[str, BackboneConfig] = field(default_factory=dict)
    router: dict[str, str] = field(default_factory=dict)  # task-type -> backbone
    env: dict[str, str] = field(default_factory=dict)     # extra env to set

    # vector memory (ChromaDB) — [vector] table
    vector_enabled: bool = False
    vector_path: Path | None = None            # default: <data_dir>/chroma

    # connected external harnesses — [harness] table (id -> install root)
    harness: dict[str, str] = field(default_factory=dict)

    # web UI server — [webui] table
    webui_host: str = "127.0.0.1"
    webui_port: int = 8756
    webui_lan: bool = False          # true → bind 0.0.0.0 (pairing required)

    # ------------------------------------------------------------------
    def resolve(self, p: Path) -> Path:
        return p if p.is_absolute() else (self.root / p)

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.home, self.resolve(self.bots_dir),
                  self.resolve(self.skills_dir), self.resolve(self.memory_shared_dir)):
            p.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

_DEFAULTS: dict[str, Any] = {
    "core": {
        "default_provider": "nvidia_nim",
        "default_model": "nvidia/nemotron-3-ultra-550b-a55b",
        "max_iterations": 40,
        "context_window": 64_000,
        "compression_threshold": 0.80,
        "fallback": [],
        "master_prompt": "",
    },
    "paths": {
        "bots": "bots",
        "skills": "skills",
        "memory_shared": "memory/shared",
    },
    "approval": {"mode": "dangerous"},
    "router": {
        "code": "opencode",
        "research": "odysseus",
        "docs": "odysseus",
        "messaging": "hermes",
        "long_running": "hermes",
        "default": "native",
    },
    "backbones": {},
    "providers": {},
    "vector": {"enabled": False, "path": ""},
    "harness": {},
    "webui": {"host": "127.0.0.1", "port": 8756, "lan": False},
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_toml(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def aisha_home() -> Path:
    env = os.environ.get("AISHA_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".aisha"


def find_project_root(start: Path | None = None) -> Path:
    """Walk upward looking for aisha.toml; fall back to cwd."""
    cur = (start or Path.cwd()).resolve()
    for candidate in [cur, *cur.parents]:
        if (candidate / "aisha.toml").is_file():
            return candidate
    return cur


def load_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def write_env(path: Path, key: str, value: str | None) -> None:
    """Set, replace, or remove ``KEY=VALUE`` in a .env file.

    Preserves comments and unrelated lines; quotes the value when it
    contains spaces or ``#`` so :func:`load_dotenv` round-trips it.
    ``value=None`` removes the key entirely.
    """
    lines: list[str] = []
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
    rendered = ""
    if value is not None:
        needs_quote = (not value) or any(c in value for c in " \t#\"'")
        rendered = f'{key}="{value}"' if needs_quote else f"{key}={value}"
    out: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        name = ""
        if stripped and not stripped.startswith("#") and "=" in stripped:
            name = stripped.partition("=")[0].strip()
        if name == key:
            if value is not None and not replaced:
                out.append(rendered)
                replaced = True
            continue          # drop old value / duplicate / cleared key
        out.append(line)
    if value is not None and not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(rendered)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(out) + "\n", encoding="utf-8")
    except OSError:
        pass


def load_config(root: Path | None = None) -> AishaConfig:
    root = (root or find_project_root()).resolve()
    home = aisha_home()

    data = _deep_merge({}, _DEFAULTS)
    data = _deep_merge(data, _read_toml(home / "aisha.toml"))
    data = _deep_merge(data, _read_toml(root / "aisha.toml"))

    core = data.get("core", {})
    paths = data.get("paths", {})
    approval = data.get("approval", {})

    providers = {
        pid: ProviderConfig(
            id=pid,
            enabled=bool(pcfg.get("enabled", True)),
            base_url=pcfg.get("base_url"),
            api_key=pcfg.get("api_key"),
            default_model=pcfg.get("default_model"),
        )
        for pid, pcfg in (data.get("providers") or {}).items()
        if isinstance(pcfg, dict)
    }
    backbones = {
        bid: BackboneConfig(
            id=bid,
            enabled=bool(bcfg.get("enabled", True)),
            command=list(bcfg.get("command", [])),
            url=bcfg.get("url"),
            options=dict(bcfg.get("options", {})),
        )
        for bid, bcfg in (data.get("backbones") or {}).items()
        if isinstance(bcfg, dict)
    }

    vector = data.get("vector") or {}
    harness = {
        str(k): str(v) for k, v in (data.get("harness") or {}).items()
        if str(v).strip()
    }
    webui = data.get("webui") or {}

    data_dir = Path(data.get("data_dir", str(home / "data"))).expanduser()

    cfg = AishaConfig(
        root=root,
        home=home,
        data_dir=data_dir,
        default_provider=str(core.get("default_provider", "nvidia_nim")),
        default_model=str(core.get("default_model", "")),
        max_iterations=int(core.get("max_iterations", 40)),
        context_window=int(core.get("context_window", 64_000)),
        compression_threshold=float(core.get("compression_threshold", 0.80)),
        fallback=[str(x) for x in (core.get("fallback") or []) if str(x).strip()],
        master_prompt=str(core.get("master_prompt", "") or ""),
        bots_dir=Path(paths.get("bots", "bots")),
        skills_dir=Path(paths.get("skills", "skills")),
        memory_shared_dir=Path(paths.get("memory_shared", "memory/shared")),
        approval=ApprovalConfig(mode=str(approval.get("mode", "dangerous"))),
        providers=providers,
        backbones=backbones,
        router={str(k): str(v) for k, v in (data.get("router") or {}).items()},
        env={str(k): str(v) for k, v in (data.get("env") or {}).items()},
        vector_enabled=bool(vector.get("enabled", False)),
        vector_path=(Path(str(vector["path"])).expanduser()
                     if str(vector.get("path") or "").strip() else None),
        harness=harness,
        webui_host=str(webui.get("host") or "127.0.0.1"),
        webui_port=int(webui.get("port") or 8756),
        webui_lan=bool(webui.get("lan", False)),
    )
    # provider keys/secrets: ~/.aisha/.env then <root>/.env (real env wins)
    for env_file in (home / ".env", root / ".env"):
        for k, v in load_dotenv(env_file).items():
            os.environ.setdefault(k, v)
    # apply extra env from config (e.g. OLLAMA_BASE_URL)
    for k, v in cfg.env.items():
        os.environ.setdefault(k, v)
    return cfg
