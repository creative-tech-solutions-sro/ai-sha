"""Tests for file-change checkpoints (src/aisha/checkpoints.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.checkpoints import CheckpointStore


def test_snapshot_restore_roundtrip(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    f = tmp_path / "file.txt"
    f.write_text("original")

    cp = store.snapshot([f], reason="before edit")
    assert cp is not None

    f.write_text("changed")
    restored = store.rollback(cp)
    assert restored == ["file.txt"]
    assert f.read_text() == "original"


def test_created_file_removed_on_rollback(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    newf = tmp_path / "newfile.txt"  # does not exist yet

    cp = store.snapshot([newf], reason="before create")
    assert cp is not None

    newf.write_text("surprise")
    assert newf.is_file()
    restored = store.rollback(cp)
    assert restored == ["newfile.txt (removed — was created)"]
    assert not newf.is_file()


def test_list_latest(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    f = tmp_path / "file.txt"
    f.write_text("v1")
    c1 = store.snapshot([f], reason="first")
    f.write_text("v2")
    c2 = store.snapshot([f], reason="second")

    items = store.list()
    assert len(items) == 2
    ids = {c["id"] for c in items}
    assert ids == {c1, c2}
    reasons = {c["id"]: c["reason"] for c in items}
    assert reasons[c1] == "first" and reasons[c2] == "second"
    assert store.latest_id() in ids


def test_rollback_unknown_raises(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    with pytest.raises(ValueError):
        store.rollback("nope")


def test_empty_root_no_checkpoints(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    assert store.list() == []
    assert store.latest_id() == ""
