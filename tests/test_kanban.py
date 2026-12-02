"""Tests for the Kanban board, model router, and the dashboard endpoint."""

from __future__ import annotations

import json

import pytest

from aisha.core.kanban import COLUMNS, KanbanBoard
from aisha.core.model_router import classify, pick_model


# ---------------------------------------------------------------- kanban ---
@pytest.fixture()
def board(tmp_path):
    return KanbanBoard(tmp_path / "kanban.json", root=tmp_path)


def test_board_starts_empty(board):
    b = board.board()
    assert b["total"] == 0
    assert [c["id"] for c in b["columns"]] == COLUMNS


def test_add_task_and_persist(tmp_path, board):
    card = board.add_task("Ship it", description="do the thing",
                           priority="high", model="ollama:qwen2.5:0.5b",
                           tags=["ui", "dash"])
    assert card["kind"] == "task"
    assert card["column"] == "todo"
    assert card["priority"] == "high"
    assert card["tags"] == ["ui", "dash"]

    # reload from disk
    again = KanbanBoard(tmp_path / "kanban.json", root=tmp_path)
    assert again.board()["total"] == 1


def test_add_artifact_variants(board):
    card = board.add_artifact("Logo", kind="code", content="<svg/>")
    assert card["kind"] == "artifact"
    assert card["artifact_kind"] == "code"
    assert card["content"] == "<svg/>"


def test_add_task_requires_title(board):
    with pytest.raises(ValueError):
        board.add_task("")


def test_add_artifact_requires_title(board):
    with pytest.raises(ValueError):
        board.add_artifact("")


def test_move_card(board):
    card = board.add_task("Move me")
    moved = board.move(card["id"], "done")
    assert moved["column"] == "done"
    cols = {c["id"]: c["cards"] for c in board.board()["columns"]}
    assert len(cols["done"]) == 1
    assert len(cols["todo"]) == 0


def test_move_unknown_column_raises(board):
    card = board.add_task("x")
    with pytest.raises(ValueError):
        board.move(card["id"], "nope")


def test_update_fields(board):
    card = board.add_task("Old title")
    upd = board.update(card["id"], title="New title", priority="low",
                       description="desc")
    assert upd["title"] == "New title"
    assert upd["priority"] == "low"
    assert upd["description"] == "desc"


def test_update_unknown_card_raises(board):
    with pytest.raises(KeyError):
        board.update("nope", title="x")


def test_delete_card(board):
    card = board.add_task("bye")
    assert board.delete(card["id"]) is True
    assert board.delete(card["id"]) is False
    assert board.board()["total"] == 0


def test_clear_board(board):
    board.add_task("a")
    board.add_task("b")
    assert board.clear() == 2
    assert board.board()["total"] == 0


def test_artifact_file_is_copied(tmp_path, board):
    src = tmp_path / "hello.txt"
    src.write_text("hi", encoding="utf-8")
    card = board.add_artifact("Doc", kind="file", path=str(src))
    stored = tmp_path / card["path"]
    assert stored.exists()
    assert stored.read_text(encoding="utf-8") == "hi"


def test_artifact_missing_file_raises(tmp_path, board):
    with pytest.raises(ValueError):
        board.add_artifact("Doc", kind="file", path=str(tmp_path / "nope.txt"))


def test_board_json_is_valid(tmp_path, board):
    board.add_task("a")
    data = json.loads((tmp_path / "kanban.json").read_text(encoding="utf-8"))
    assert data["cards"][0]["title"] == "a"


# ---------------------------------------------------------- model router ---
@pytest.mark.parametrize("prompt,expected", [
    ("ping", "small"),
    ("list the files", "small"),
    ("summarize this file", "small"),
    ("refactor the auth module and add tests", "medium"),
    ("x " * 200, "large"),
])
def test_classify(prompt, expected):
    assert classify(prompt) == expected


def test_pick_model_buckets():
    assert pick_model("x", mode="small") == "ollama:qwen2.5:0.5b"
    assert pick_model("x", mode="medium") == "ollama:qwen3:8b"
    assert pick_model("x", mode="large") == "ollama:qwen2.5:32b"


def test_pick_model_manual_wins():
    assert pick_model("x", mode="manual", manual="nvidia_nim:gpt-5.2") \
        == "nvidia_nim:gpt-5.2"


def test_pick_model_respects_available():
    models = ["groq:llama-3.1-8b-instant"]
    assert pick_model("x", mode="small", available=models) == \
        "groq:llama-3.1-8b-instant"


def test_pick_model_auto_uses_heuristic():
    assert pick_model("ping") == "ollama:qwen2.5:0.5b"


def test_pick_model_auto_respects_available():
    models = ["ollama:qwen3:32b"]
    got = pick_model("ping", available=models)
    assert got in models
