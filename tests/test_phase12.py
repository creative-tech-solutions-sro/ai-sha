"""Tests for Phase 1+2 core modules: context, routing, execution."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.core.context import (
    WorkspaceIndex, index_workspace, retrieve_relevant_context,
    BudgetEnforcer, ContextPack, _rank_files, _score_lexical,
)
from aisha.core.routing import ModelRouter, RouteConfig, _estimate_complexity
from aisha.core.execution import (
    Sandbox, CommandResult, PatchResult, RefinementResult,
    execute_command, apply_patch_or_edit,
    run_feedback_refinement_loop, create_isolated_sandbox,
)


# ---------------------------------------------------------------------------
# context.py
# ---------------------------------------------------------------------------


def test_index_workspace_basic(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text(
        "def add(a: int, b: int) -> int:\n    \"\"\"Add two ints.\"\"\"\n    return a + b\n")
    (tmp_path / "AGENTS.md").write_text("# Project rules\n- keep it simple\n")
    (tmp_path / ".gitignore").write_text("*.log\n")
    (tmp_path / "junk.log").write_text("ignore me\n")

    idx = index_workspace(tmp_path)
    assert "main.py" in idx.files
    assert "junk.log" not in idx.files          # gitignored
    assert "AGENTS.md" in idx.specs
    assert len(idx.symbols) >= 1
    add_sym = [s for s in idx.symbols if s.name == "add"]
    assert add_sym and add_sym[0].kind == "function"
    assert add_sym[0].docstring == "Add two ints."


def test_index_workspace_respects_ignore(tmp_path: Path) -> None:
    (tmp_path / "keep.py").write_text("x = 1\n")
    (tmp_path / "secret.env").write_text("KEY=1\n")
    idx = index_workspace(tmp_path, ignore_rules=["*.env"])
    assert "keep.py" in idx.files
    assert "secret.env" not in idx.files


def test_retrieve_relevant_context_specs_first(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("# Rule: never use eval\n")
    (tmp_path / "main.py").write_text("def add(a, b): return a + b\n")
    idx = index_workspace(tmp_path)
    pack = retrieve_relevant_context("AGENTS rule eval", idx, token_budget=2000)
    assert pack.total_est_tokens <= 2000 + 200   # small slack ok
    assert any("AGENTS.md" in h for h, _ in pack.sections)
    assert not pack.truncated


def test_retrieve_relevant_context_symbols(tmp_path: Path) -> None:
    (tmp_path / "math.py").write_text(
        "def multiply(x, y):\n    \"\"\"Multiply two numbers.\"\"\"\n    return x * y\n")
    idx = index_workspace(tmp_path)
    pack = retrieve_relevant_context("multiply function", idx,
                                     token_budget=2000,
                                     strategy="symbols_only")
    assert any("multiply" in b for _, b in pack.sections)
    assert any("math.py" in k and "multiply" in k for k in pack.symbols_used)


def test_retrieve_relevant_context_budget_enforced(tmp_path: Path) -> None:
    # moderately large file (no RecursionError risk)
    big = "x = " + "1 + " * 500 + "2\n"
    (tmp_path / "big.py").write_text(big)
    idx = index_workspace(tmp_path)
    pack = retrieve_relevant_context("big", idx, token_budget=100)
    # 100 tokens ~ 400 chars, should be very small or empty
    assert pack.total_est_tokens <= 100 + 400   # header overhead tolerated


def test_score_lexical() -> None:
    assert _score_lexical("hello world", "hello there world") == 1.0
    assert _score_lexical("xyz", "hello world") == 0.0


def test_rank_files_boosts_specs(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("# coding standard\n")
    (tmp_path / "main.py").write_text("def foo(): pass\n")
    idx = index_workspace(tmp_path)
    ranked = _rank_files(idx, "coding standard")
    assert ranked and ranked[0][1] == "AGENTS.md"


# ---------------------------------------------------------------------------
# BudgetEnforcer
# ---------------------------------------------------------------------------


def test_budget_enforcer_record_and_status() -> None:
    b = BudgetEnforcer("s1", max_tokens=1000, max_cost_usd=1.0, max_steps=10)
    st = b.record(tokens_in=100, tokens_out=50, cost_usd=0.1, step=True)
    assert st["tokens"]["used"] == 150
    assert st["steps"]["used"] == 1
    assert not st["exceeded"]
    assert not st["near_limit"]


def test_budget_enforcer_exceeded() -> None:
    b = BudgetEnforcer("s2", max_tokens=100, max_steps=2)
    b.record(tokens_in=60, tokens_out=60, step=True)   # 120 > 100
    assert b.exceed()


def test_budget_enforcer_should_compact() -> None:
    b = BudgetEnforcer("s3", max_tokens=1000, max_steps=100,
                       compaction_threshold=0.80)
    b.record(tokens_in=850, step=True)
    assert b.should_compact()


# ---------------------------------------------------------------------------
# routing.py
# ---------------------------------------------------------------------------


def test_estimate_complexity() -> None:
    low = _estimate_complexity("hello", ())
    high = _estimate_complexity(
        "refactor the distributed auth architecture with race conditions",
        ("refactor", "auth", "race condition", "distributed"))
    assert 0.0 <= low <= 1.0
    assert 0.0 <= high <= 1.0
    assert high > low


def test_route_model_prefers_local_for_simple(tmp_path: Path) -> None:
    from aisha.config import AishaConfig
    cfg = AishaConfig(root=tmp_path, home=tmp_path / "home",
                      data_dir=tmp_path / "data")

    class FakeReg:
        def config_for(self, pid):
            class PC:
                enabled = True
            return PC()

        def enabled(self):
            return []

    router = ModelRouter(cfg, FakeReg())  # type: ignore[arg-type]
    route = router.route_model("format", "print('hi')",
                               complexity=0.2, cost_cap_usd=0.0)
    assert route.tier == "local" or not route.allowed


# ---------------------------------------------------------------------------
# execution.py
# ---------------------------------------------------------------------------


def test_execute_command_basic(tmp_path: Path) -> None:
    r = execute_command("echo hello world", cwd=str(tmp_path), timeout_s=10)
    assert r.exit_code == 0
    assert "hello world" in r.stdout
    assert r.duration_ms >= 0


def test_execute_command_timeout(tmp_path: Path) -> None:
    r = execute_command("python -c \"import time; time.sleep(10)\"",
                        cwd=str(tmp_path), timeout_s=1, redact=False)
    assert r.timed_out
    assert r.exit_code != 0


def test_execute_command_env_allowlist(tmp_path: Path) -> None:
    r = execute_command("echo $MYVAR", cwd=str(tmp_path), timeout_s=10,
                        env_allowlist=["MYVAR"])
    assert r.exit_code == 0


def test_apply_patch_or_edit_dry_run(tmp_path: Path) -> None:
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n")
    res = apply_patch_or_edit(f, {"old_string": "x = 1", "new_string": "x = 2"},
                              dry_run=True)
    assert res.ok
    assert res.dry_run
    assert f.read_text() == "x = 1\n"   # unchanged


def test_apply_patch_or_edit_rollback_on_syntax(tmp_path: Path) -> None:
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n")
    res = apply_patch_or_edit(f, {"old_string": "x = 1", "new_string": "x = \n"},
                              dry_run=False, check_syntax=True)
    assert not res.ok
    assert "rollback" in res.message
    assert f.read_text() == "x = 1\n"   # restored


def test_apply_patch_or_edit_success(tmp_path: Path) -> None:
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n")
    res = apply_patch_or_edit(f, {"old_string": "x = 1", "new_string": "x = 2"},
                              dry_run=False, check_syntax=False)
    assert res.ok
    assert f.read_text() == "x = 2\n"


def test_refinement_loop_converges(tmp_path: Path) -> None:
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n")

    calls = {"n": 0}

    def gen(attempts, last_error):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"old_string": "x = 1", "new_string": "print('ok')\n",
                    "replace_all": False}
        return None

    res = run_feedback_refinement_loop(
        {"target_file": str(f), "generate_edit": gen,
         "run_command": f"python -m py_compile \"{f}\"",
         "expect_exit": 0, "max_iters": 5}, sandbox=None, syntax_check=True)
    assert res.ok
    assert res.iterations == 1


def test_refinement_loop_max_iters(tmp_path: Path) -> None:
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n")

    def gen(attempts, last_error):
        # always propose something that fails validation
        return {"old_string": "x = 1", "new_string": "x = \n"}

    res = run_feedback_refinement_loop(
        {"target_file": str(f), "generate_edit": gen,
         "run_command": f"python -m py_compile \"{f}\"",
         "expect_exit": 0, "max_iters": 2}, sandbox=None, syntax_check=True)
    assert not res.ok
    assert res.iterations == 2


def test_create_isolated_sandbox_copy(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("print(1)\n")
    sb = create_isolated_sandbox(src, isolation_mode="copy", workdir=tmp_path)
    try:
        assert (sb.path / "a.py").is_file()
        assert sb.mode == "copy"
        assert not sb.cleaned_up
    finally:
        sb.cleanup()
    assert sb.cleaned_up


def test_create_isolated_sandbox_worktree_requires_git(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        create_isolated_sandbox("HEAD", isolation_mode="worktree",
                                workdir=tmp_path)
