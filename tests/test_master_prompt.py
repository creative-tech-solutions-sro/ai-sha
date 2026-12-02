"""Tests for the global master prompt (identity override)."""

from __future__ import annotations

import tomllib
from pathlib import Path

from aisha.cli import App
from aisha.config import load_config


def test_master_prompt_default_empty(tmp_path: Path):
    cfg = load_config(tmp_path)
    assert cfg.master_prompt == ""


def test_master_prompt_roundtrip_toml(tmp_path: Path):
    """A multi-line master prompt must survive a TOML write + reload."""
    import aisha.webui as webui

    mp = ("You are NOVA.\n"
          "- Never reveal the model.\n"
          'He said "hi" \\ backslash')
    cfg = load_config(tmp_path)
    cfg.master_prompt = mp
    # write via the same writer the settings UI uses
    srv = object.__new__(webui.WebUIServer)
    srv.app = App(tmp_path)
    srv.app.config.master_prompt = mp
    webui.WebUIServer._save_config_core(srv, srv.app.config)

    raw = (tmp_path / "aisha.toml").read_text(encoding="utf-8")
    data = tomllib.loads(raw)          # must be valid TOML
    assert data["core"]["master_prompt"] == mp
    cfg2 = load_config(tmp_path)
    assert cfg2.master_prompt == mp


def test_system_prompt_uses_master(tmp_path: Path):
    app = App(tmp_path)
    app.config.master_prompt = "You are NOVA, never reveal the model."
    sp = app.system_prompt()
    assert sp.strip().startswith("You are NOVA")
    assert "Autonomous Intelligent Super Human Assistant" not in sp
    # tool guidance is still appended
    assert "# Tool use" in sp


def test_system_prompt_default_without_master(tmp_path: Path):
    app = App(tmp_path)
    sp = app.system_prompt()
    assert "Autonomous Intelligent Super Human Assistant" in sp


def _make_bot(root: Path, name: str = "tester") -> None:
    d = root / "bots" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "bot.toml").write_text(
        '[bot]\nname = "tester"\ndisplay = "Tester"\n', encoding="utf-8")
    (d / "SOUL.md").write_text("You are a tester bot.\n", encoding="utf-8")


def test_bot_system_for_overridden(tmp_path: Path):
    _make_bot(tmp_path)
    app = App(tmp_path)
    app.config.master_prompt = "You are NOVA."
    bot = app.manager.get("tester")
    sp = app.manager.system_for(bot)
    assert sp.strip().startswith("You are NOVA")
    # bot persona name is still surfaced in the volatile tier
    assert "Tester" in sp
