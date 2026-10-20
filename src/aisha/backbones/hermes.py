"""Hermes backbone — drives the Hermes Agent CLI headlessly.

Confirmed contract (docs/audit/hermes.md §9):

    hermes -z "PROMPT" [--provider P --model M] [--usage-file path]
    # stdout = final response text ONLY; exit codes: 0 ok · 1 no text ·
    # 2 failed/partial · 130 interrupted. `--usage-file` JSON is written even
    # on failure (tokens, cost, completed/failed/partial, turn_exit_reason).
    # `-z` spawns/attaches a gateway daemon (cold start boots one) and runs
    # unattended (approvals bypassed).

Probe order falls back to `hermes chat -q/-Q` for older builds. Override the
invocation entirely with [backbones.hermes] options.args_template.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

from ..core.events import (
    ErrorEvent,
    Event,
    RunFinished,
    StatusEvent,
    TextDelta,
    Usage,
    UsageEvent,
)
from .base import BackboneRequest, Health

# candidate one-shot invocations (probe order — `-z` is the confirmed one)
_CANDIDATES: list[list[str]] = [
    ["-z", "{prompt}"],
    ["--oneshot", "{prompt}"],
    ["chat", "-q", "{prompt}"],
    ["chat", "-Q", "{prompt}"],
    ["--prompt", "{prompt}"],
    ["-p", "{prompt}"],
]

_ONESHOT_PREFIXES = ("-z", "--oneshot")
_EXIT_MEANING = {
    1: "completed turn produced no text",
    2: "failed or partial run (budget/stopped), or a usage error",
    130: "interrupted",
}


class HermesBackbone:
    id = "hermes"
    label = "Hermes Agent (CLI)"

    def __init__(self, config):
        self.config = config
        bcfg = config.backbones.get("hermes")
        self._cmd: list[str] = list(bcfg.command) if bcfg and bcfg.command else ["hermes"]
        opts = bcfg.options if bcfg else {}
        self._args_template: list[str] | None = (
            list(opts["args_template"]) if opts.get("args_template") else None)
        # hermes provider names differ from AISHA's catalog ids (audit §3),
        # so model forwarding is opt-in: options.pass_model = true
        self._pass_model = bool(opts.get("pass_model", False))
        self._working_template: list[str] | None = None

    def _binary(self) -> str | None:
        return shutil.which(self._cmd[0])

    def _env(self) -> dict[str, str]:
        import os
        env = {**os.environ, **{k: str(v) for k, v in
                                (self.config.env or {}).items()}}
        mode = getattr(getattr(self.config, "approval", None), "mode", "dangerous")
        if mode == "never":
            # unattended: let hermes run tools without approval prompts
            env.setdefault("HERMES_YOLO_MODE", "1")
        return env

    # ------------------------------------------------------------------
    async def health(self) -> Health:
        exe = self._binary()
        if not exe:
            return Health(ok=False,
                          detail=f"'{self._cmd[0]}' not found on PATH "
                                 f"(install: hermes-agent.nousresearch.com)")
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env())
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            version = (out.decode(errors="replace") or "").strip().splitlines()
            return Health(ok=proc.returncode == 0,
                          version=version[0] if version else "",
                          detail=exe, url=exe)
        except (asyncio.TimeoutError, OSError) as exc:
            return Health(ok=False, detail=str(exc))

    # ------------------------------------------------------------------
    def _model_args(self, ref: str | None) -> list[str]:
        if not ref or not self._pass_model:
            return []
        head, sep, tail = ref.partition(":")
        if sep and head and "/" not in head and tail:
            return ["--provider", head, "--model", tail]
        return ["--model", ref]

    async def _run_once(self, template: list[str], prompt: str,
                         model_ref: str | None = None,
                         timeout: float = 600.0,
                         ) -> tuple[int, str, str, dict | None]:
        """Returns (exit_code, stdout, stderr, usage_dict)."""
        exe = self._binary()
        assert exe is not None
        args = [exe, *[a.replace("{prompt}", prompt) for a in template],
                *self._model_args(model_ref)]
        usage_path: Path | None = None
        if template and template[0] in _ONESHOT_PREFIXES:
            # --usage-file has no effect outside -z (audit §9); only pass it there
            usage_path = Path(tempfile.mkdtemp(prefix="aisha-hermes-")) / "usage.json"
            args += ["--usage-file", str(usage_path)]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.config.root),
            env=self._env(),
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, "", "[hermes timeout]", None
        stdout = out.decode(encoding="utf-8", errors="replace")
        stderr = err.decode(encoding="utf-8", errors="replace")
        usage: dict | None = None
        if usage_path and usage_path.exists():
            try:
                usage = json.loads(usage_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                usage = None
        return proc.returncode, stdout, stderr, usage

    async def _resolve_template(self, prompt: str,
                                model_ref: str | None) -> list[str] | None:
        if self._args_template:
            return self._args_template
        if self._working_template:
            return self._working_template
        # probe with a tiny prompt (first -z run may boot a gateway daemon)
        probe = "Reply with OK only."
        for template in _CANDIDATES:
            code, out, _, _ = await self._run_once(template, probe,
                                                   model_ref, timeout=120.0)
            if code == 0 and out.strip():
                self._working_template = template
                return template
        return None

    # ------------------------------------------------------------------
    async def stream(self, req: BackboneRequest) -> AsyncIterator[Event]:
        session_id = req.session_id or "aisha"
        if not self._binary():
            yield ErrorEvent("hermes backbone: CLI not found on PATH")
            yield RunFinished(reason="error", session_id=session_id)
            return
        try:
            template = await self._resolve_template(req.prompt, req.model)
            if template is None:
                yield ErrorEvent(
                    "hermes backbone: no working one-shot invocation found — "
                    "set [backbones.hermes] options.args_template in aisha.toml "
                    "(see docs/audit/hermes.md §9)")
                yield RunFinished(reason="error", session_id=session_id)
                return
            yield StatusEvent(
                "hermes: running headless one-shot "
                "(first run starts a gateway daemon)…")
            code, stdout, stderr, usage = await self._run_once(
                template, req.prompt, req.model)

            if usage:
                tokens = {k: int(usage.get(k) or 0)
                          for k in ("input_tokens", "output_tokens")}
                if tokens["input_tokens"] or tokens["output_tokens"]:
                    yield UsageEvent(Usage(
                        input_tokens=tokens["input_tokens"],
                        output_tokens=tokens["output_tokens"]))

            text = stdout.strip()
            if code == 0:
                yield TextDelta(text or "(hermes produced no output)")
                yield RunFinished(reason="stop", session_id=session_id)
                return
            if code == 1:
                # exit 1: completed turn produced no text
                yield ErrorEvent("hermes completed but produced no text")
                yield RunFinished(reason="error", session_id=session_id)
                return
            reason_hint = ""
            if usage:
                reason_hint = str(usage.get("turn_exit_reason") or "")
            detail = reason_hint or _EXIT_MEANING.get(code, "")
            tail = (stderr.strip() or text)[:400]
            if code == 130:
                yield ErrorEvent(f"hermes interrupted{': ' + tail if tail else ''}")
                yield RunFinished(reason="aborted", session_id=session_id)
                return
            yield ErrorEvent(
                f"hermes exited {code}"
                + (f" ({detail})" if detail else "")
                + (f": {tail}" if tail else ""))
            yield RunFinished(reason="error", session_id=session_id)
        except Exception as exc:  # noqa: BLE001
            yield ErrorEvent(f"hermes backbone: {exc}")
            yield RunFinished(reason="error", session_id=session_id)

    async def aclose(self) -> None:
        return None
