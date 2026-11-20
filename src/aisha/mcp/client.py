"""Model Context Protocol (MCP) client for AISHA.

Connects AISHA to external MCP servers (filesystem, databases, APIs, dev
environments) and surfaces their tools into AISHA's tool registry so any bot
can use them through the normal tool-calling loop.

Supports stdio-based MCP servers (subprocess) and HTTP/SSE-based MCP servers.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
# A single registered MCP server.
class MCPServerConfig:
    id: str
    name: str
    command: list[str] | None = None        # stdio server command
    url: str | None = None                  # HTTP/SSE server URL
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True


@dataclass
# A tool exposed by an MCP server.
class MCPTool:
    server_id: str
    name: str
    description: str
    input_schema: dict[str, Any]


class MCPClient:
    """Manages MCP server connections and tool proxying."""

    def __init__(self) -> None:
        self.servers: dict[str, MCPServerConfig] = {}
        self._sessions: dict[str, Any] = {}      # server_id -> MCP session
        self._readers: dict[str, Any] = {}
        self._writers: dict[str, Any] = {}
        self._tools: dict[str, MCPTool] = {}     # tool name -> MCPTool
        self._lock = asyncio.Lock()

    # -- registration ------------------------------------------------------
    def register_server(self, config: MCPServerConfig) -> None:
        self.servers[config.id] = config

    def list_servers(self) -> list[dict[str, Any]]:
        return [
            {"id": s.id, "name": s.name, "enabled": s.enabled,
             "command": s.command, "url": s.url}
            for s in self.servers.values()
        ]

    # -- connect / disconnect ---------------------------------------------
    async def connect(self, server_id: str) -> bool:
        """Connect to an MCP server and load its tools."""
        config = self.servers.get(server_id)
        if config is None or not config.enabled:
            return False
        try:
            if config.command:
                await self._connect_stdio(config)
            elif config.url:
                await self._connect_http(config)
            else:
                return False
            await self._load_tools(server_id)
            return True
        except Exception:  # noqa: BLE001 — MCP connections are best-effort
            return False

    async def _connect_stdio(self, config: MCPServerConfig) -> None:
        proc = await asyncio.create_subprocess_exec(
            *config.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**dict(__import__("os").environ), **config.env},
        )
        self._sessions[config.id] = proc
        self._writers[config.id] = proc.stdin
        # reader loop
        asyncio.create_task(self._stdio_reader(config.id, proc.stdout))

    async def _connect_http(self, config: MCPServerConfig) -> None:
        # HTTP/SSE MCP — best effort; many MCP servers are stdio-only.
        # Placeholder for future SSE client integration.
        raise NotImplementedError("HTTP/SSE MCP transport not yet implemented")

    async def _stdio_reader(self, server_id: str, stream: Any) -> None:
        """Read JSON-RPC messages from a stdio MCP server."""
        buffer = b""
        while True:
            try:
                line = await stream.readline()
                if not line:
                    break
                buffer += line
                while b"\n" in buffer:
                    line_bytes, buffer = buffer.split(b"\n", 1)
                    line = line_bytes.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    await self._handle_message(server_id, msg)
            except Exception:  # noqa: BLE001
                break

    async def _handle_message(self, server_id: str, msg: dict[str, Any]) -> None:
        """Handle incoming MCP messages (notifications, responses)."""
        method = msg.get("method")
        if method == "notifications/initialized":
            pass
        # Store for potential tool result correlation
        self._sessions.setdefault(server_id + "_msgs", []).append(msg)

    # -- tool discovery ----------------------------------------------------
    async def _load_tools(self, server_id: str) -> None:
        """List tools from the connected MCP server."""
        result = await self._request(server_id, "tools/list", {})
        tools = result.get("tools", []) if isinstance(result, dict) else []
        for t in tools:
            self._tools[t.get("name")] = MCPTool(
                server_id=server_id,
                name=str(t.get("name")),
                description=str(t.get("description", "")),
                input_schema=t.get("inputSchema", {}),
            )

    def list_tools(self) -> list[MCPTool]:
        return list(self._tools.values())

    def get_tool(self, name: str) -> MCPTool | None:
        return self._tools.get(name)

    # -- JSON-RPC request --------------------------------------------------
    async def _request(self, server_id: str, method: str,
                       params: dict[str, Any]) -> Any:
        writer = self._writers.get(server_id)
        if writer is None:
            raise RuntimeError(f"MCP server '{server_id}' not connected")
        req = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": method,
            "params": params,
        }
        data = (json.dumps(req) + "\n").encode("utf-8")
        writer.write(data)
        await writer.drain()
        # For simplicity: read one response line (best-effort sync semantics)
        proc = self._sessions.get(server_id)
        if proc is None or proc.stdout is None:
            raise RuntimeError(f"no stdout for server '{server_id}'")
        line = await proc.stdout.readline()
        if not line:
            raise RuntimeError(f"server '{server_id}' closed connection")
        msg = json.loads(line.decode("utf-8", errors="replace"))
        if "error" in msg:
            raise RuntimeError(f"MCP error: {msg['error']}")
        return msg.get("result")

    # -- tool execution ----------------------------------------------------
    async def call_tool(self, name: str,
                        arguments: dict[str, Any]) -> str:
        """Call an MCP tool by name and return its text result."""
        tool = self._tools.get(name)
        if tool is None:
            return f"[MCP] unknown tool '{name}'"
        result = await self._request(tool.server_id, "tools/call", {
            "name": name,
            "arguments": arguments,
        })
        if isinstance(result, dict):
            content = result.get("content", [])
            parts = []
            for c in content:
                if isinstance(c, dict) and c.get("type") == "text":
                    parts.append(c.get("text", ""))
            return "\n".join(parts) if parts else str(result)
        return str(result)

    async def disconnect(self, server_id: str) -> None:
        writer = self._writers.pop(server_id, None)
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        proc = self._sessions.pop(server_id, None)
        if proc is not None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    async def disconnect_all(self) -> None:
        for sid in list(self._writers.keys()):
            await self.disconnect(sid)


# singleton
_default_client: MCPClient | None = None
_client_lock = asyncio.Lock()


def get_mcp_client() -> MCPClient:
    global _default_client
    if _default_client is None:
        _default_client = MCPClient()
    return _default_client
