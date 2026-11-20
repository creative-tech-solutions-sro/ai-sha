"""MCP tool registration — exposes connected MCP tools to AISHA's tool loop.

Registers a single ``mcp_call`` tool that dispatches to any tool exposed by a
connected MCP server. Individual MCP tools are also registered under
``mcp:<server>.<tool>`` names when discovered.
"""

from __future__ import annotations

from .registry import REGISTRY


def _mcp_client():
    from ..mcp.client import get_mcp_client

    return get_mcp_client()


@REGISTRY.tool(
    "mcp_call",
    "Call a tool on a connected MCP (Model Context Protocol) server. "
    "Specify the tool name (e.g. 'mcp:<server>.<tool>' or just '<tool>') and "
    "arguments as a JSON object. Returns the tool's text result.",
    {
        "type": "object",
        "properties": {
            "tool": {
                "type": "string",
                "description": "MCP tool name (e.g. 'read_file' or 'fs:read_file')",
            },
            "arguments": {
                "type": "object",
                "description": "Arguments to pass to the MCP tool",
                "default": {},
            },
        },
        "required": ["tool"],
    },
    approval="dangerous",
    source="mcp",
)
def mcp_call(ctx, tool: str, arguments: dict[str, Any] | None = None) -> str:
    client = _mcp_client()
    # resolve tool name: 'mcp:<server>.<tool>' or '<tool>'
    target = tool
    if ":" in tool and not tool.startswith("mcp:"):
        # e.g. 'fs:read_file' -> server 'fs', tool 'read_file'
        server, _, tname = tool.partition(":")
        client_tools = {t.name: t for t in client.list_tools()}
        match = [t for t in client.list_tools()
                 if t.server_id == server and t.name == tname]
        if match:
            target = match[0].name
    elif tool.startswith("mcp:"):
        target = tool[len("mcp:"):]

    import asyncio

    try:
        result = asyncio.run(client.call_tool(target, arguments or {}))
    except Exception as exc:  # noqa: BLE001
        return f"[MCP] tool '{tool}' failed: {exc}"
    return str(result)


def register_discovered_tools() -> None:
    """Register every discovered MCP tool into AISHA's registry."""
    client = _mcp_client()
    for t in client.list_tools():
        # only register if not already present
        if REGISTRY.get(f"mcp:{t.server_id}.{t.name}") is None:
            _register_mcp_tool(t)


def _register_mcp_tool(tool: MCPTool) -> None:
    name = f"mcp:{tool.server_id}.{tool.name}"

    def _make_handler(tool_name: str):
        async def _handler(ctx, **kwargs):
            client = _mcp_client()
            try:
                result = asyncio.run(
                    client.call_tool(tool_name, kwargs or {}))
            except Exception as exc:  # noqa: BLE001
                return f"[MCP] tool '{tool_name}' failed: {exc}"
            return str(result)
        return _handler

    REGISTRY.register(
        type("ToolSpec", (), {
            "name": name,
            "description": tool.description or f"MCP tool from {tool.server_id}",
            "parameters": tool.input_schema or {
                "type": "object", "properties": {},
            },
            "handler": _make_handler(tool.name),
            "approval": "dangerous",
            "source": "mcp",
        })()
    )
