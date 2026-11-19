"""Sandboxed execution & feedback refinement loop (Phase 2).

Responsibilities:
  * create_isolated_sandbox()   — git worktree / directory isolation
  * execute_command()           — audited shell runner with env allowlist
  * apply_patch_or_edit()       — atomic file patch with dry-run + rollback
  * run_feedback_refinement_loop() — edit → run → parse errors → re-edit

Everything is designed to be *fail-closed*: a failed syntax check, test, or
gate blocks the next step rather than silently proceeding.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class Sandbox:
    """An isolated working directory (git worktree or plain copy)."""
    id: str
    path: Path
    base_ref: str | None          # git ref the worktree was created from
    mode: str                     # "worktree" | "copy" | "none"
    created_at: float = field(default_factory=time.time)
    cleaned_up: bool = False

    def cleanup(self) -> None:
        if self.cleaned_up:
            return
        if self.mode == "worktree" and self.path.is_dir():
            try:
                subprocess.run(["git", "worktree", "remove", "--force",
                                str(self.path)], cwd=self.path.parent,
                               capture_output=True, check=False)
            except Exception:  # noqa: BLE001
                pass
        elif self.mode == "copy" and self.path.is_dir():
            shutil.rmtree(self.path, ignore_errors=True)
        self.cleaned_up = True

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.cleanup()


@dataclass
class CommandResult:
    """Result of an executed command."""
    command: str
    cwd: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool
    env_filtered: list[str] = field(default_factory=list)


@dataclass
class PatchResult:
    """Result of applying a patch/edit."""
    path: str
    ok: bool
    dry_run: bool
    message: str
    backup: str | None = None       # path to .aisha rollback checkpoint
    diff: str = ""
    syntax_ok: bool | None = None   # Python compile check result


@dataclass
class RefinementAttempt:
    """One iteration of the feedback refinement loop."""
    iteration: int
    edit: PatchResult
    run: CommandResult | None
    ok: bool
    error_summary: str = ""


@dataclass
class RefinementResult:
    """Outcome of run_feedback_refinement_loop."""
    ok: bool
    iterations: int
    attempts: list[RefinementAttempt]
    final_message: str


# ---------------------------------------------------------------------------
# Sandbox creation
# ---------------------------------------------------------------------------


def create_isolated_sandbox(base_ref: str | Path | None = None,
                            isolation_mode: str = "worktree",
                            workdir: str | Path | None = None) -> Sandbox:
    """Create an isolated working directory.

    Modes:
      * ``worktree`` — `git worktree add` from ``base_ref`` (or HEAD). Fails
        closed if not inside a git repo or the ref is invalid.
      * ``copy``     — shallow copy of ``base_ref`` path into a temp dir.
      * ``none``     — a fresh empty temp dir (no isolation from host).
    """
    mode = isolation_mode.lower()
    if mode not in ("worktree", "copy", "none"):
        raise ValueError(f"unknown isolation_mode '{isolation_mode}'")

    base = Path(workdir or Path.cwd()).resolve()
    sandbox_id = hashlib.sha256(
        f"{base_ref}:{time.time()}".encode()).hexdigest()[:12]
    parent = base / ".aisha" / "sandboxes"
    parent.mkdir(parents=True, exist_ok=True)
    path = parent / sandbox_id

    if mode == "worktree":
        if not (base / ".git").is_dir() and not _git_dir(base):
            raise RuntimeError(
                f"worktree mode requires a git repo at {base}")
        ref = base_ref if isinstance(base_ref, str) else "HEAD"
        proc = subprocess.run(
            ["git", "worktree", "add", "--detach", str(path), ref],
            cwd=str(base), capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(
                f"git worktree add failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return Sandbox(id=sandbox_id, path=path, base_ref=ref, mode="worktree")

    if mode == "copy":
        src = Path(base_ref).resolve() if base_ref else base
        if not src.is_dir():
            raise RuntimeError(f"copy mode requires a directory: {src}")
        shutil.copytree(src, path,
                        ignore=shutil.ignore_patterns(
                            ".git", "__pycache__", "*.pyc", ".pytest_cache",
                            "node_modules", ".venv", "dist", "build"))
        return Sandbox(id=sandbox_id, path=path, base_ref=str(src),
                       mode="copy")

    # mode == "none"
    path.mkdir(parents=True, exist_ok=True)
    return Sandbox(id=sandbox_id, path=path, base_ref=None, mode="none")


def _git_dir(start: Path) -> bool:
    try:
        proc = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                              cwd=str(start), capture_output=True,
                              text=True, timeout=10)
        return proc.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Audited command execution
# ---------------------------------------------------------------------------


_ENV_BLOCKLIST = ("AISHA_API_KEY", "NVIDIA_API_KEY", "OPENAI_API_KEY",
                  "ANTHROPIC_API_KEY", "AWS_SECRET", "GITHUB_TOKEN")


def execute_command(command: str, cwd: str | Path = ".",
                    timeout_s: int = 120,
                    env_allowlist: list[str] | None = None,
                    redact: bool = True) -> CommandResult:
    """Run a shell command with auditing, timeout, and env control.

    * ``env_allowlist`` — only these vars are passed through (plus a minimal
      safe default set). When None, a conservative default is used.
    * Secret env vars are never passed to the child process.
    * Output is captured and redacted for common secret patterns.
    """
    cwd_path = Path(cwd).resolve()
    start = time.monotonic()
    timed_out = False

    base_env = {"PATH", "HOME", "USER", "LANG", "LC_ALL", "PYTHONUNBUFFERED"}
    allowed = set(env_allowlist or []) | base_env
    child_env = {k: v for k, v in os.environ.items() if k in allowed}
    # never leak secrets
    for k in _ENV_BLOCKLIST:
        child_env.pop(k, None)

    filtered = [k for k in sorted(os.environ)
                if k not in allowed and k not in _ENV_BLOCKLIST]

    try:
        proc = subprocess.run(
            command, shell=True, cwd=str(cwd_path),
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=child_env, timeout=timeout_s)
        exit_code = proc.returncode
        stdout, stderr = proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = -1
        stdout, stderr = "", f"[timeout after {timeout_s}s]"
    except FileNotFoundError as exc:
        return CommandResult(command, str(cwd_path), -127, "", str(exc),
                             0, timed_out, filtered)
    except OSError as exc:
        return CommandResult(command, str(cwd_path), -1, "", str(exc), 0,
                             timed_out, filtered)

    duration_ms = int((time.monotonic() - start) * 1000)
    if redact:
        stdout = _redact_secrets(stdout)
        stderr = _redact_secrets(stderr)
    return CommandResult(command, str(cwd_path), exit_code, stdout, stderr,
                         duration_ms, timed_out, filtered)


_SECRET_PATTERNS = [
    (re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?([^'\"]{6,})['\"]?"),
     r"\1=***REDACTED***"),
    (re.compile(r"\b[A-Za-z0-9]{20,}\b"), None),  # placeholder for entropy
]


def _redact_secrets(text: str) -> str:
    for pat, repl in _SECRET_PATTERNS:
        if repl:
            text = pat.sub(repl, text)
    return text


# ---------------------------------------------------------------------------
# Atomic patch / edit with rollback
# ---------------------------------------------------------------------------


def _python_syntax_ok(path: Path) -> bool:
    try:
        compile(path.read_text(encoding="utf-8", errors="replace"),
                str(path), "exec")
        return True
    except SyntaxError:
        return False
    except Exception:  # noqa: BLE001
        return None


def apply_patch_or_edit(target_file: str | Path,
                        diff_or_edits: str | dict[str, Any],
                        dry_run: bool = False,
                        backup_dir: str | Path | None = None,
                        check_syntax: bool = True) -> PatchResult:
    """Apply a file change atomically with optional dry-run and rollback.

    ``diff_or_edits`` can be:
      * a unified diff string (applied via `patch` semantics when available,
        otherwise best-effort line replacement)
      * a dict {"path": ..., "old_string": ..., "new_string": ...,
                "replace_all": ...} for exact-string replacement

    Returns a :class:`PatchResult` with ``syntax_ok`` set for Python files
    when ``check_syntax`` is True. On any failure, ``ok=False`` and no file
    is modified (unless dry_run=True, in which case nothing is ever written).
    """
    target = Path(target_file)
    backup_dir = Path(backup_dir or target.parent / ".aisha" / "rollbacks")
    backup_dir.mkdir(parents=True, exist_ok=True)

    if isinstance(diff_or_edits, dict):
        old_s = diff_or_edits.get("old_string", "")
        new_s = diff_or_edits.get("new_string", "")
        replace_all = bool(diff_or_edits.get("replace_all", False))
        if not target.is_file():
            return PatchResult(str(target), False, dry_run,
                               "file not found")
        text = target.read_text(encoding="utf-8", errors="replace")
        count = text.count(old_s)
        if count == 0:
            return PatchResult(str(target), False, dry_run,
                               "old_string not found")
        if count > 1 and not replace_all:
            return PatchResult(str(target), False, dry_run,
                               f"ambiguous: {count} matches")
        new_text = text.replace(old_s, new_s) \
            if replace_all else text.replace(old_s, new_s, 1)
        diff = "\n".join(difflib.unified_diff(
            text.splitlines(), new_text.splitlines(),
            fromfile=str(target), tofile=str(target), lineterm=""))
    else:
        # unified diff string — best effort line-based apply
        if not target.is_file():
            return PatchResult(str(target), False, dry_run,
                               "file not found")
        text = target.read_text(encoding="utf-8", errors="replace")
        new_text = _apply_unified_diff(text, diff_or_edits)
        if new_text is None:
            return PatchResult(str(target), False, dry_run,
                               "patch could not be applied cleanly")
        diff = diff_or_edits

    # dry run: report only, no writes
    if dry_run:
        syntax_ok = None
        if check_syntax and target.suffix == ".py":
            tmp = Path(tempfile.gettempdir()) / f"aisha_dry_{hashlib.sha256(new_text.encode()).hexdigest()[:8]}.py"
            tmp.write_text(new_text, encoding="utf-8")
            syntax_ok = _python_syntax_ok(tmp)
            try:
                tmp.unlink()
            except OSError:
                pass
        return PatchResult(str(target), True, True, "dry run — no changes",
                           diff=diff, syntax_ok=syntax_ok)

    # create rollback backup
    backup_path = backup_dir / (target.name + ".bak." +
                                hashlib.sha256(
                                    target.read_text(encoding="utf-8",
                                                     errors="replace").encode()).hexdigest()[:8])
    shutil.copy2(target, backup_path)

    target.write_text(new_text, encoding="utf-8")

    syntax_ok = None
    if check_syntax and target.suffix == ".py":
        syntax_ok = _python_syntax_ok(target)
        if syntax_ok is False:
            # roll back immediately — fail-closed on syntax errors
            shutil.copy2(backup_path, target)
            return PatchResult(str(target), False, False,
                               "rollback: Python syntax error after edit",
                           backup=str(backup_path), diff=diff,
                           syntax_ok=False)

    return PatchResult(str(target), True, False,
                       "applied", backup=str(backup_path),
                       diff=diff, syntax_ok=syntax_ok)


def _apply_unified_diff(text: str, diff: str) -> str | None:
    """Best-effort apply of a unified diff. Returns new text or None."""
    lines = text.splitlines(keepends=True)
    diff_lines = diff.splitlines()
    i = 0
    out: list[str] = []
    src_idx = 0
    while i < len(diff_lines):
        line = diff_lines[i]
        if line.startswith("--- ") or line.startswith("+++ "):
            i += 1
            continue
        if line.startswith("@@"):
            i += 1
            continue
        if line.startswith(" "):
            out.append(lines[src_idx] if src_idx < len(lines) else "")
            src_idx += 1
            i += 1
        elif line.startswith("-"):
            src_idx += 1
            i += 1
        elif line.startswith("+"):
            out.append(line[1:] + "\n")
            i += 1
        else:
            i += 1
    # append any remaining source lines
    while src_idx < len(lines):
        out.append(lines[src_idx])
        src_idx += 1
    return "".join(out) if out else None


# ---------------------------------------------------------------------------
# Feedback refinement loop
# ---------------------------------------------------------------------------


_ERROR_PATTERNS = [
    (re.compile(r"File \"([^\"]+)\", line (\d+)"), "file_line"),
    (re.compile(r"SyntaxError: (.+)"), "syntax"),
    (re.compile(r"(Error|Exception): (.+)"), "generic"),
    (re.compile(r"ModuleNotFoundError: (.+)"), "import"),
    (re.compile(r"ImportError: (.+)"), "import"),
]


def _summarize_error(stderr: str, stdout: str) -> str:
    text = stderr or stdout or ""
    for pat, kind in _ERROR_PATTERNS:
        m = pat.search(text)
        if m:
            return f"{kind}: {m.group(0)[:200]}"
    return text.strip()[:300] or "unknown error"


def run_feedback_refinement_loop(task_spec: dict[str, Any],
                                 max_iters: int = 5,
                                 sandbox: Sandbox | None = None,
                                 syntax_check: bool = True) -> RefinementResult:
    """Automated edit → run → parse → re-edit loop.

    ``task_spec`` keys:
      * ``target_file``   — file to edit (required)
      * ``generate_edit`` — callable(attempts, last_error) -> diff_or_edits
                            (the agent/model proposes the change)
      * ``run_command``   — shell command to validate (e.g. pytest, mypy)
      * ``expect_exit``   — expected exit code (default 0)
      * ``max_iters``     — override per-call cap

    The loop stops when the command exits with ``expect_exit``, ``max_iters``
    is reached, or the edit generator returns ``None``. Each failed attempt
    is recorded; the final result carries the full attempt history for
    observability / skill distillation.
    """
    max_iters = int(task_spec.get("max_iters", max_iters))
    target_file = task_spec.get("target_file")
    if not target_file:
        return RefinementResult(False, 0, [], "target_file is required")

    generate_edit = task_spec.get("generate_edit")
    run_command = task_spec.get("run_command")
    expect_exit = int(task_spec.get("expect_exit", 0))

    attempts: list[RefinementAttempt] = []
    last_error = ""

    for iteration in range(1, max_iters + 1):
        # 1. propose edit
        try:
            edit_spec = generate_edit(attempts, last_error) if generate_edit else None
        except Exception as exc:  # noqa: BLE001
            edit_spec = None
            last_error = f"edit generator failed: {exc}"
        if edit_spec is None:
            break

        # 2. apply patch (atomic, rollback on syntax error)
        edit = apply_patch_or_edit(target_file, edit_spec,
                                   dry_run=False,
                                   check_syntax=syntax_check)
        if not edit.ok:
            attempts.append(RefinementAttempt(
                iteration=iteration, edit=edit, run=None, ok=False,
                error_summary=edit.message))
            last_error = edit.message
            continue

        # 3. run validation command
        run_result: CommandResult | None = None
        if run_command:
            run_result = execute_command(run_command, cwd=str(
                Path(target_file).parent if Path(target_file).is_absolute()
                else Path.cwd()), timeout_s=300)
            ok = run_result.exit_code == expect_exit
        else:
            ok = edit.syntax_ok is not False
            run_result = None

        attempt = RefinementAttempt(
            iteration=iteration, edit=edit, run=run_result, ok=ok,
            error_summary=_summarize_error(
                run_result.stderr if run_result else "",
                run_result.stdout if run_result else "") if not ok else "")
        attempts.append(attempt)

        if ok:
            return RefinementResult(True, iteration, attempts,
                                    "validation passed")
        last_error = attempt.error_summary

    return RefinementResult(False, max_iters, attempts,
                            f"refinement did not converge in {max_iters} iters")
