"""Shared fixtures — an isolated AishaConfig pointed at a temp root/home."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.config import (
    AishaConfig,
    ApprovalConfig,
    BackboneConfig,
    ProviderConfig,
)


@pytest.fixture
def cfg(tmp_path: Path) -> AishaConfig:
    """A config rooted in a temp dir with isolated home + data."""
    root = tmp_path / "proj"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    return AishaConfig(
        root=root,
        home=home,
        data_dir=home / "data",
        default_provider="nvidia_nim",
        default_model="nvidia/nemotron-3-ultra-550b-a55b",
        max_iterations=8,
        context_window=64_000,
        bots_dir=Path("bots"),
        skills_dir=Path("skills"),
        memory_shared_dir=Path("memory/shared"),
        approval=ApprovalConfig(mode="never"),
        providers={},
        backbones={},
        router={"default": "native"},
        env={},
    )
