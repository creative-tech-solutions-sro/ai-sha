"""Tests for event hooks (src/aisha/hooks.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.hooks import HOOK_EVENTS, HookRunner


def test_no_config_no_hooks(tmp_path: Path) -> None:
    hr = HookRunner(tmp_path)
    for ev in HOOK_EVENTS:
        assert not hr.enabled(ev)


def test_reads_hooks_toml(tmp_path: Path) -> None:
    (tmp_path / "hooks.toml").write_text(
        'pre_tool = ["echo tool={tool}"]\n'
        'post_tool = ["echo done status={status}"]\n'
        'on_error = ["echo err={error}"]\n'
        'on_run_start = []\n'
        'on_run_end = []\n')
    hr = HookRunner(tmp_path)
    assert hr.enabled("pre_tool")
    assert hr.enabled("post_tool")
    assert hr.enabled("on_error")
    assert not hr.enabled("on_run_start")
    assert not hr.enabled("on_run_end")


def test_fire_does_not_crash_on_bad_shell(tmp_path: Path) -> None:
    # fire should never raise, even if the command fails / is nonsense
    (tmp_path / "hooks.toml").write_text('pre_tool = ["this is not a cmd xyz"]\n')
    hr = HookRunner(tmp_path)
    import asyncio

    asyncio.run(hr.fire("pre_tool", tool="read_file", args="{}"))
    assert hr.enabled("pre_tool")
