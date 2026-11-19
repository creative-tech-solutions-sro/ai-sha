"""Tests for Phase 3 core/gates.py — permissions, verification gates,
fail-closed enforcement, secret redaction."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.core.gates import (
    evaluate_permission_policy, mint_override_token,
    run_verification_gates, assert_fail_closed_gate, GateBlockedError,
    redact_secrets_and_pii, gate_python_syntax, gate_secret_scan,
    GateVerdict, PermissionDecision,
)


# ---------------------------------------------------------------------------
# permission policy
# ---------------------------------------------------------------------------


def test_permission_low_allows_interactive() -> None:
    d = evaluate_permission_policy("read_file", risk_tier="low",
                                   mode="interactive")
    assert d.allowed is True


def test_permission_high_denies_interactive_without_token() -> None:
    d = evaluate_permission_policy("git_commit", risk_tier="critical",
                                   mode="interactive")
    assert d.allowed is False
    assert "requires" in d.reason


def test_permission_high_allows_with_override_token() -> None:
    tok = mint_override_token("git_commit")
    d = evaluate_permission_policy("git_commit", risk_tier="critical",
                                   mode="interactive",
                                   override_token=tok)
    assert d.allowed is True


def test_permission_deny_all_blocks() -> None:
    d = evaluate_permission_policy("read_file", risk_tier="low",
                                   mode="deny_all")
    assert d.allowed is False


def test_permission_headless_high_denies() -> None:
    d = evaluate_permission_policy("shell", risk_tier="high",
                                   mode="headless")
    assert d.allowed is False


def test_permission_auto_approve_low_allows_high_denies() -> None:
    d1 = evaluate_permission_policy("read_file", risk_tier="low",
                                    mode="auto_approve")
    assert d1.allowed is True
    d2 = evaluate_permission_policy("git_commit", risk_tier="critical",
                                    mode="auto_approve")
    assert d2.allowed is False


def test_permission_override_single_use() -> None:
    tok = mint_override_token("shell")
    d1 = evaluate_permission_policy("shell", risk_tier="critical",
                                    mode="interactive",
                                    override_token=tok)
    assert d1.allowed is True
    d2 = evaluate_permission_policy("shell", risk_tier="critical",
                                    mode="interactive",
                                    override_token=tok)
    assert d2.allowed is False  # already used


# ---------------------------------------------------------------------------
# verification gates
# ---------------------------------------------------------------------------


def test_gate_python_syntax_pass(tmp_path: Path) -> None:
    f = tmp_path / "ok.py"
    f.write_text("x = 1\ndef foo():\n    return x\n")
    res = gate_python_syntax(("ok.py",), tmp_path)
    assert res.passed is True


def test_gate_python_syntax_fail(tmp_path: Path) -> None:
    f = tmp_path / "bad.py"
    f.write_text("x = \n")
    res = gate_python_syntax(("bad.py",), tmp_path)
    assert res.passed is False


def test_gate_secret_scan_detects(tmp_path: Path) -> None:
    f = tmp_path / "config.py"
    f.write_text('API_KEY = "sk-live-abcdefghijklmnop12345678"\n')
    res = gate_secret_scan(("config.py",), tmp_path)
    assert res.passed is False
    assert "secret" in res.detail.lower() or "sk-" in res.detail.lower()


def test_gate_secret_scan_clean(tmp_path: Path) -> None:
    f = tmp_path / "clean.py"
    f.write_text("x = 1\nprint('hello')\n")
    res = gate_secret_scan(("clean.py",), tmp_path)
    assert res.passed is True


def test_run_verification_gates_all_pass(tmp_path: Path) -> None:
    f = tmp_path / "ok.py"
    f.write_text("x = 1\n")
    from aisha.core.gates import gate_python_syntax, gate_secret_scan
    verdict = run_verification_gates(("ok.py",), tmp_path,
                                     gates=(gate_python_syntax,
                                           gate_secret_scan))
    assert isinstance(verdict, GateVerdict)
    assert verdict.passed is True


def test_run_verification_gates_fail_closed(tmp_path: Path) -> None:
    f = tmp_path / "bad.py"
    f.write_text("x = \n")
    from aisha.core.gates import gate_python_syntax
    verdict = run_verification_gates(("bad.py",), tmp_path,
                                     gates=(gate_python_syntax,),
                                     fail_closed=True)
    assert verdict.passed is False
    assert "FAIL-CLOSED" in verdict.summary


# ---------------------------------------------------------------------------
# fail-closed enforcement
# ---------------------------------------------------------------------------


def test_assert_fail_closed_gate_passes() -> None:
    verdict = GateVerdict(passed=True, gates=[], summary="all good")
    assert_fail_closed_gate(verdict, action="commit")  # should not raise


def test_assert_fail_closed_gate_blocks() -> None:
    verdict = GateVerdict(passed=False, gates=[],
                          summary="FAIL-CLOSED: syntax error")
    with pytest.raises(GateBlockedError):
        assert_fail_closed_gate(verdict, action="commit")


def test_assert_fail_closed_gate_override() -> None:
    tok = mint_override_token("commit")
    verdict = GateVerdict(passed=False, gates=[],
                          summary="FAIL-CLOSED: blocked")
    assert_fail_closed_gate(verdict, override_token=tok, action="commit")


# ---------------------------------------------------------------------------
# secret redaction
# ---------------------------------------------------------------------------


def test_redact_secrets_email() -> None:
    out = redact_secrets_and_pii("contact alice@example.com for help")
    assert "[EMAIL]" in out
    assert "alice@example.com" not in out


def test_redact_secrets_ssn() -> None:
    out = redact_secrets_and_pii("ssn 123-45-6789")
    assert "[SSN]" in out


def test_redact_secrets_api_key() -> None:
    out = redact_secrets_and_pii('API_KEY = "sk-live-abcdef1234567890"')
    assert "[REDACTED]" in out
    assert "sk-live-abcdef1234567890" not in out


def test_redact_secrets_hash_policy() -> None:
    out = redact_secrets_and_pii("api_key=abcdef1234567890", policy="hash")
    assert "[HASH:" in out
    assert "abcdef1234567890" not in out


def test_redact_secrets_dict() -> None:
    out = redact_secrets_and_pii({"email": "alice@example.com", "x": 1})
    assert "[EMAIL]" in out


# ---------------------------------------------------------------------------
# pre_commit_gates convenience
# ---------------------------------------------------------------------------


def test_pre_commit_gates(tmp_path: Path) -> None:
    f = tmp_path / "ok.py"
    f.write_text("x = 1\n")
    decision = evaluate_permission_policy(
        "git_commit", risk_tier="critical", mode="interactive",
        files=("ok.py",),
        override_token=mint_override_token("git_commit"))
    assert decision.allowed is True
    from aisha.core.gates import gate_python_syntax, gate_secret_scan
    verdict = run_verification_gates(("ok.py",), tmp_path,
                                     gates=(gate_python_syntax,
                                           gate_secret_scan))
    assert verdict.passed is True


def test_pre_commit_gates_blocks_on_bad_syntax(tmp_path: Path) -> None:
    f = tmp_path / "bad.py"
    f.write_text("x = \n")
    decision = evaluate_permission_policy(
        "git_commit", risk_tier="critical", mode="interactive",
        files=("bad.py",),
        override_token=mint_override_token("git_commit"))
    assert decision.allowed is True
    from aisha.core.gates import gate_python_syntax
    verdict = run_verification_gates(("bad.py",), tmp_path,
                                     gates=(gate_python_syntax,),
                                     fail_closed=True)
    assert verdict.passed is False
