"""Builtin tool: shell execution."""

from __future__ import annotations

import subprocess

from .registry import REGISTRY

_SHELL_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Command line to execute"},
        "timeout": {"type": "integer", "description": "Seconds before kill (default 120)",
                    "default": 120},
    },
    "required": ["command"],
}


@REGISTRY.tool(
    "shell",
    "Execute a shell command in the working directory. Returns stdout+stderr "
    "and the exit code. Use for builds, git, package managers, scripts.",
    _SHELL_SCHEMA,
    approval="dangerous",
)
def shell(ctx, command: str, timeout: int = 120) -> str:
    timeout = max(1, min(int(timeout or 120), 600))
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(ctx.cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"[timeout after {timeout}s] command: {command}"
    except FileNotFoundError as exc:
        return f"[not found] {exc}"

    out = proc.stdout or ""
    err = proc.stderr or ""
    parts = []
    if out:
        parts.append(out)
    if err:
        parts.append(f"[stderr]\n{err}" if out else err)
    parts.append(f"[exit code: {proc.returncode}]")
    return "\n".join(parts)
