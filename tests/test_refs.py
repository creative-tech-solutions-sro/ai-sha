"""Tests for @file / @url / @image context references (src/aisha/refs.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.refs import collect_images, expand_refs


def test_expands_local_file(tmp_path: Path) -> None:
    f = tmp_path / "notes.txt"
    f.write_text("hello from notes")
    prompt, attached = asyncio_run(
        expand_refs("read @notes.txt", tmp_path))
    assert "hello from notes" in prompt
    assert "notes.txt" in attached


def test_expands_path_with_separator(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    f = sub / "deep.txt"
    f.write_text("deep content")
    prompt, attached = asyncio_run(
        expand_refs("use @sub/deep.txt", tmp_path))
    assert "deep content" in prompt


def test_image_extension_only_expands_as_text_too(tmp_path: Path) -> None:
    f = tmp_path / "pic.png"
    f.write_bytes(b"PNG-ish bytes")
    # text expansion path should still surface content (it's binary-ish but
    # read_text handles it); image collection path turns it into data: url
    imgs = collect_images("see @pic.png", tmp_path)
    assert len(imgs) == 1
    assert imgs[0].startswith("data:image/png;base64,")


def test_collect_images_remote_passthrough() -> None:
    imgs = collect_images("look at @https://example.com/cat.png please",
                          Path("."))
    assert imgs == ["https://example.com/cat.png"]


def test_collect_images_outside_root_blocked(tmp_path: Path) -> None:
    outside = tmp_path.parent / "leak.png"
    outside.write_bytes(b"x")
    imgs = collect_images(f"@{outside}", tmp_path)
    assert imgs == []


def test_collect_images_cap(tmp_path: Path) -> None:
    for i in range(6):
        (tmp_path / f"img{i}.png").write_bytes(b"x")
    imgs = collect_images(" ".join(f"@img{i}.png" for i in range(6)), tmp_path)
    assert len(imgs) == 4


def test_email_not_expanded(tmp_path: Path) -> None:
    prompt, attached = asyncio_run(
        expand_refs("mail me at alice@example.com", tmp_path))
    assert prompt == "mail me at alice@example.com"
    assert attached == []


def test_unknown_ref_ignored(tmp_path: Path) -> None:
    prompt, attached = asyncio_run(expand_refs("read @nope.txt", tmp_path))
    assert prompt == "read @nope.txt"
    assert attached == []


def test_directory_listing(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("a")
    (sub / "b.txt").write_text("b")
    prompt, attached = asyncio_run(expand_refs("@sub/.", tmp_path))
    assert "- a.txt" in prompt
    assert "- b.txt" in prompt


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
