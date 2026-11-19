"""Event hooks — run shell commands at lifecycle points (Hermes-style).

``hooks.toml`` at the project root:

.. code-block:: toml

    pre_tool     = ["echo tool={tool} started"]
    post_tool    = []
    on_error     = ["echo failed: {error}"]
    on_run_start = []
    on_run_end   = []

Commands run with the host shell; ``{field}`` placeholders are substituted
(``{tool}``, ``{status}``, ``{result}``, ``{error}``, ``{prompt}``,
``{reason}``). Hook failures are swallowed — they never break a run.
"""

from __future__ import annotations

import asyncio
import subprocess
import tomllib
from pathlib import Path
from typing import Any

HOOK_EVENTS = ("pre_tool", "post_tool", "on_error", "on_run_start",
               "on_run_end")
HOOK_TIMEOUT = 30.0
_FIELD_LIMIT = 400


class HookRunner:
    def __init__(self, root: Path):
        self.commands: dict[str, list[str]] = {e: [] for e in HOOK_EVENTS}
        path = root / "hooks.toml"
        if not path.is_file():
            return
        try:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError):
            return
        table = data.get("hooks", data) if isinstance(data, dict) else {}
        if not isinstance(table, dict):
            return
        for event in HOOK_EVENTS:
            cmds = table.get(event) or []
            if isinstance(cmds, str):
                cmds = [cmds]
            if isinstance(cmds, list):
                self.commands[event] = [str(c) for c in cmds if str(c).strip()]

    def enabled(self, event: str) -> bool:
        return bool(self.commands.get(event))

    async def fire(self, event: str, **fields: Any) -> None:
        """Run every command registered for ``event`` (failures ignored)."""
        cmds = self.commands.get(event) or []
        if not cmds:
            return
        subs = {k: str(v).replace("\r", " ").replace("\n", " ")[:_FIELD_LIMIT]
                for k, v in fields.items()}
        for cmd in cmds:
            try:
                rendered = cmd.format(**subs)
            except (KeyError, IndexError, ValueError):
                rendered = cmd  # keep the raw command on bad fields
            try:
                await asyncio.to_thread(
                    subprocess.run, rendered, shell=True,
                    timeout=HOOK_TIMEOUT, capture_output=True, text=True)
            except Exception:  # noqa: BLE001 — hooks must never break a run
                pass


def tool_extras(root: Path) -> dict[str, Any]:
    """Shared ``ToolContext.extra`` entries: hooks + checkpoint store."""
    from .checkpoints import CheckpointStore

    return {"hooks": HookRunner(root), "checkpoints": CheckpointStore(root)}
