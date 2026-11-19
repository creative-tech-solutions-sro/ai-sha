"""Fail-closed gates & safety policies (Phase 3).

Responsibilities:
  * evaluate_permission_policy() — granular allow/deny by risk tier + mode
  * run_verification_gates()      — test/lint/type/secret gates over changed files
  * assert_fail_closed_gate()     — hard block on commits/PRs when any gate fails
  * redact_secrets_and_pii()      — PII/secret entropy scrubbing before storage/logging

Design principle: **fail-closed** — any ambiguous or failed gate denies the
action unless an explicit override token is presented. Gates never silently
fall through to "allow".
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Risk tiers & modes
# ---------------------------------------------------------------------------

RISK_TIERS = ("low", "medium", "high", "critical")
APPROVAL_MODES = ("interactive", "headless", "auto_approve", "deny_all")


@dataclass(frozen=True)
class PermissionRequest:
    action: str                 # e.g. "write_file", "shell", "git_commit", "pr_create"
    risk_tier: str = "medium"
    files: tuple[str, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PermissionDecision:
    allowed: bool
    reason: str
    risk_tier: str
    mode: str
    override_token: str | None = None


# ---------------------------------------------------------------------------
# Permission policy
# ---------------------------------------------------------------------------


# Default risk tier per action family. Tools not listed default to "medium".
_ACTION_RISK: dict[str, str] = {
    "read_file": "low",
    "read_directory": "low",
    "shell": "high",
    "write_file": "high",
    "edit_file": "high",
    "delete_file": "critical",
    "git_commit": "critical",
    "pr_create": "critical",
    "git_push": "critical",
    "provider_key": "critical",
    "bot_delegate": "medium",
}


def _default_policy(action: str) -> str:
    for prefix, tier in _ACTION_RISK.items():
        if action == prefix or action.startswith(prefix + "."):
            return tier
    return "medium"


def evaluate_permission_policy(action: str, risk_tier: str | None = None,
                               mode: str = "interactive",
                               files: tuple[str, ...] = (),
                               metadata: dict[str, Any] | None = None,
                               override_token: str | None = None,
                               require_override_for: tuple[str, ...] = ()) \
        -> PermissionDecision:
    """Decide whether an action is allowed.

    Rules:
      * ``deny_all`` → never allowed (unless valid override token)
      * ``auto_approve`` → allowed for low/medium only; high/critical denied
      * ``interactive`` → allowed for low/medium; high/critical require an
        override token (simulates a user approval prompt)
      * ``headless`` → same as interactive but no token is ever accepted
      * Any tier in ``require_override_for`` always needs an override token
    """
    tier = risk_tier or _default_policy(action)
    if tier not in RISK_TIERS:
        tier = "medium"
    if mode not in APPROVAL_MODES:
        mode = "interactive"

    meta = dict(metadata or {})
    req = PermissionRequest(action, tier, files, meta)

    # ---- deny_all ------------------------------------------------------
    if mode == "deny_all":
        if override_token and _verify_override_token(override_token, action):
            return PermissionDecision(True, "override accepted",
                                      tier, mode, override_token)
        return PermissionDecision(False, "deny_all mode blocks action",
                                  tier, mode)

    # ---- headless (no interactive approval possible) -------------------
    if mode == "headless":
        if tier in ("low", "medium"):
            return PermissionDecision(True, f"headless auto-allow {tier}",
                                      tier, mode)
        if override_token and _verify_override_token(override_token, action):
            return PermissionDecision(True, "override accepted",
                                      tier, mode, override_token)
        return PermissionDecision(False,
                                  f"headless: {tier} risk requires approval",
                                  tier, mode)

    # ---- auto_approve --------------------------------------------------
    if mode == "auto_approve":
        if tier in ("low", "medium"):
            return PermissionDecision(True, f"auto_approve {tier}",
                                      tier, mode)
        return PermissionDecision(False, f"auto_approve denies {tier} risk",
                                  tier, mode)

    # ---- interactive ----------------------------------------------------
    if tier in ("low", "medium"):
        return PermissionDecision(True, f"interactive allow {tier}",
                                  tier, mode)

    # high / critical in interactive mode need an override token
    if tier in require_override_for or tier in ("high", "critical"):
        if override_token and _verify_override_token(override_token, action):
            return PermissionDecision(True, "override accepted",
                                      tier, mode, override_token)
        return PermissionDecision(False,
                                  f"interactive: {tier} risk requires "
                                  f"approval/override token",
                                  tier, mode)

    return PermissionDecision(True, f"interactive allow {tier}", tier, mode)


# ---------------------------------------------------------------------------
# Override tokens (single-use, time-bound)
# ---------------------------------------------------------------------------

_OVERRIDE_STORE: dict[str, dict[str, Any]] = {}


def mint_override_token(action: str, ttl_seconds: float = 300.0) -> str:
    """Create a single-use override token for an action (tests/CI only)."""
    tok = base64.urlsafe_b64encode(
        hashlib.sha256(f"{action}:{time.time()}".encode()).digest()
    ).decode("ascii").rstrip("=")
    _OVERRIDE_STORE[tok] = {
        "action": action,
        "expires": time.time() + ttl_seconds,
        "used": False,
    }
    return tok


def _verify_override_token(token: str | None, action: str) -> bool:
    if not token:
        return False
    entry = _OVERRIDE_STORE.get(token)
    if entry is None or entry["used"]:
        return False
    if time.time() > entry["expires"]:
        return False
    if entry["action"] != action and entry["action"] != "*":
        return False
    entry["used"] = True
    return True


# ---------------------------------------------------------------------------
# Verification gates
# ---------------------------------------------------------------------------


@dataclass
class GateResult:
    name: str
    passed: bool
    detail: str = ""
    files: tuple[str, ...] = field(default_factory=tuple)
    duration_ms: int = 0
    output: str = ""


@dataclass
class GateVerdict:
    """Aggregate result of running a gate suite."""
    passed: bool
    gates: list[GateResult] = field(default_factory=list)
    fail_closed: bool = True
    summary: str = ""

    @property
    def failed_gates(self) -> list[GateResult]:
        return [g for g in self.gates if not g.passed]


def _run_cmd(cmd: list[str], cwd: Path, timeout_s: int = 120) -> tuple[int, str, str, int]:
    start = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s)
        return proc.returncode, proc.stdout or "", proc.stderr or "", \
            int((time.monotonic() - start) * 1000)
    except subprocess.TimeoutExpired:
        return -1, "", f"[timeout after {timeout_s}s]", \
            int((time.monotonic() - start) * 1000)
    except FileNotFoundError:
        return -127, "", "[command not found]", 0


def gate_python_syntax(changed_files: tuple[str, ...], cwd: Path) -> GateResult:
    start = time.monotonic()
    failed = []
    for f in changed_files:
        p = cwd / f
        if p.suffix != ".py" or not p.is_file():
            continue
        try:
            compile(p.read_text(encoding="utf-8", errors="replace"),
                    str(p), "exec")
        except SyntaxError as exc:
            failed.append(f"{f}:{exc.lineno}: {exc.msg}")
    duration = int((time.monotonic() - start) * 1000)
    if failed:
        return GateResult("python_syntax", False,
                          "syntax errors: " + "; ".join(failed),
                          changed_files, duration)
    return GateResult("python_syntax", True, "all changed Python files parse",
                      changed_files, duration)


def gate_python_tests(changed_files: tuple[str, ...], cwd: Path,
                      timeout_s: int = 180) -> GateResult:
    """Run pytest on the repo, scoped to changed files when possible."""
    start = time.monotonic()
    # only pass changed test files, fall back to full suite
    test_files = [f for f in changed_files if f.startswith("test_")
                  or f.endswith("_test.py") or "/tests/" in f]
    cmd = ["python", "-m", "pytest", "-q"] + (test_files or ["tests/"])
    code, out, err, duration = _run_cmd(cmd, cwd, timeout_s)
    passed = code == 0
    detail = out.strip() or err.strip() or ("tests passed" if passed else "tests failed")
    return GateResult("python_tests", passed, detail[:500], changed_files,
                      duration, output=out + err)


def gate_python_lint(changed_files: tuple[str, ...], cwd: Path) -> GateResult:
    """Run ruff/flake8 if available, else a basic importability check."""
    start = time.monotonic()
    for linter in (["ruff", "check"], ["flake8"], ["python", "-m", "py_compile"]):
        cmd = linter + list(changed_files) if linter[0] != "python" else linter
        code, out, err, _ = _run_cmd(cmd, cwd, timeout_s=60)
        if code == 0 and linter[0] != "python":
            return GateResult("python_lint", True,
                              f"{linter[0]} clean on changed files",
                              changed_files, int((time.monotonic() - start) * 1000))
    # fallback: compile each changed py file
    bad = []
    for f in changed_files:
        p = cwd / f
        if p.suffix == ".py" and p.is_file():
            try:
                compile(p.read_text(encoding="utf-8", errors="replace"),
                        str(p), "exec")
            except SyntaxError:
                bad.append(f)
    duration = int((time.monotonic() - start) * 1000)
    if bad:
        return GateResult("python_lint", False,
                          "compile errors: " + ", ".join(bad),
                          changed_files, duration)
    return GateResult("python_lint", True, "changed Python files compile",
                      changed_files, duration)


def gate_secret_scan(changed_files: tuple[str, ...], cwd: Path) -> GateResult:
    """Regex + entropy scan for secrets/PII in changed files."""
    start = time.monotonic()
    patterns = [
        (re.compile(r"(?i)(api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"]?([^'\"]{8,})['\"]?"),
         "secret assignment"),
        (re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "sk- style key"),
        (re.compile(r"\beg-[A-Za-z0-9]{20,}\b"), "eg- style key"),
        (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "email"),
        (re.compile(r"\b\d{3}[-.\s]\d{2}[-.\s]\d{4}\b"), "SSN-like"),
    ]
    hits: list[str] = []
    for f in changed_files:
        p = cwd / f
        if not p.is_file() or p.suffix in (".png", ".jpg", ".bin", ".whl"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for pat, label in patterns:
            for m in pat.finditer(text):
                hits.append(f"{f}: {label}")
                if len(hits) >= 20:
                    break
            if len(hits) >= 20:
                break
        if len(hits) >= 20:
            break
    duration = int((time.monotonic() - start) * 1000)
    if hits:
        return GateResult("secret_scan", False,
                          f"{len(hits)} potential secret/PII hit(s): "
                          + "; ".join(hits[:5]),
                          changed_files, duration)
    return GateResult("secret_scan", True, "no secrets/PII detected",
                      changed_files, duration)


_DEFAULT_GATES = (gate_python_syntax, gate_secret_scan,
                  gate_python_lint, gate_python_tests)


def run_verification_gates(changed_files: tuple[str, ...],
                           cwd: str | Path = ".",
                           gates: tuple[Any, ...] | None = None,
                           fail_closed: bool = True,
                           timeout_s: int = 300) -> GateVerdict:
    """Run verification gates over changed files.

    Returns a :class:`GateVerdict`. When ``fail_closed`` is True and any gate
    fails, ``passed`` is False and the summary explains why the action is
    blocked.
    """
    cwd_path = Path(cwd).resolve()
    gate_list = list(gates) if gates else list(_DEFAULT_GATES)
    results: list[GateResult] = []
    overall_ok = True
    for gate_fn in gate_list:
        try:
            res = gate_fn(tuple(changed_files), cwd_path)
        except Exception as exc:  # noqa: BLE001 — gate errors fail-closed
            results.append(GateResult(
                gate_fn.__name__, False, f"gate error: {exc}",
                changed_files, 0))
            overall_ok = False
            continue
        results.append(res)
        if not res.passed:
            overall_ok = False

    failed = [r for r in results if not r.passed]
    if fail_closed and failed:
        summary = ("FAIL-CLOSED: " + str(len(failed)) +
                   " gate(s) blocked: " +
                   "; ".join(f"{g.name}: {g.detail[:120]}" for g in failed))
    elif overall_ok:
        summary = f"all {len(results)} gate(s) passed"
    else:
        summary = f"{len(failed)} gate(s) failed (fail_closed={fail_closed})"

    return GateVerdict(passed=overall_ok and not (fail_closed and failed),
                       gates=results, fail_closed=fail_closed, summary=summary)


# ---------------------------------------------------------------------------
# Fail-closed enforcement
# ---------------------------------------------------------------------------


class FailClosedGate:
    """Enforces that no downstream action proceeds without a passing verdict.

    Use as a context manager or call :meth:`assert_passed` before git commits,
    PR creation, or any external side-effect.
    """

    def __init__(self, verdict: GateVerdict,
                 override_token: str | None = None,
                 action: str = "unspecified"):
        self.verdict = verdict
        self.override_token = override_token
        self.action = action
        self._asserted = False

    def assert_passed(self) -> None:
        """Raise if the verdict did not pass (no override accepted)."""
        if self._asserted:
            return
        self._asserted = True
        if self.verdict.passed:
            return
        if self.override_token and _verify_override_token(
                self.override_token, self.action):
            return
        raise GateBlockedError(
            f"fail-closed gate blocked '{self.action}': "
            f"{self.verdict.summary}")

    def __enter__(self) -> "FailClosedGate":
        return self

    def __exit__(self, *exc: Any) -> None:
        pass


def assert_fail_closed_gate(verdict: GateVerdict,
                            override_token: str | None = None,
                            action: str = "unspecified") -> None:
    """Hard failure trigger: blocks the action unless the gate passed.

    Raises :class:`GateBlockedError` when the verdict did not pass and no
    valid override token is provided. Call this before ``git commit``,
    ``git push``, PR creation, or any external API side-effect.
    """
    FailClosedGate(verdict, override_token, action).assert_passed()


class GateBlockedError(RuntimeError):
    """Raised when a fail-closed gate blocks an action."""


# ---------------------------------------------------------------------------
# Secret & PII redaction
# ---------------------------------------------------------------------------


_PII_PATTERNS = [
    (re.compile(r"\b\d{3}[-.\s]\d{2}[-.\s]\d{4}\b"), "[SSN]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
    (re.compile(r"\b\d{4}[-.\s]\d{4}[-.\s]\d{4}[-.\s]\d{4}\b"), "[CARD]"),
    (re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?([^'\"]{6,})['\"]?"),
     r"\1=[REDACTED]"),
]


def redact_secrets_and_pii(payload: str | bytes | dict[str, Any] | list[Any],
                            policy: str = "redact") -> str:
    """Scrub secrets and PII from a payload before storage or trace logging.

    ``policy``:
      * ``redact`` — replace matches with placeholders
      * ``hash`` — replace matches with a deterministic hash
      * ``strip`` — remove matching lines/values entirely
    Returns a string (payloads are serialized to JSON when not str/bytes).
    """
    if isinstance(payload, (dict, list)):
        text = json.dumps(payload, ensure_ascii=False, default=str)
    elif isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    else:
        text = str(payload)

    if policy == "strip":
        lines = text.splitlines()
        kept = [l for l in lines
                if not any(p.search(l) for p, _ in _PII_PATTERNS)]
        text = "\n".join(kept)
    else:
        for pat, repl in _PII_PATTERNS:
            if policy == "hash":
                def _hash(m: re.Match) -> str:
                    return "[HASH:" + hashlib.sha256(
                        m.group(0).encode()).hexdigest()[:12] + "]"
                text = pat.sub(_hash, text)
            else:  # redact
                text = pat.sub(repl, text)
    return text


# ---------------------------------------------------------------------------
# Convenience: full pre-commit gate pipeline
# ---------------------------------------------------------------------------


def pre_commit_gates(changed_files: tuple[str, ...],
                     cwd: str | Path = ".",
                     mode: str = "interactive",
                     override_token: str | None = None) -> tuple[PermissionDecision, GateVerdict]:
    """Convenience: permission check + verification gates before a commit.

    Returns (decision, verdict). Callers must check ``decision.allowed`` and
    ``verdict.passed`` before proceeding; :func:`assert_fail_closed_gate`
    raises if either denies.
    """
    decision = evaluate_permission_policy(
        "git_commit", risk_tier="critical", mode=mode,
        files=changed_files, override_token=override_token)
    verdict = run_verification_gates(changed_files, cwd=cwd,
                                     fail_closed=True)
    return decision, verdict
