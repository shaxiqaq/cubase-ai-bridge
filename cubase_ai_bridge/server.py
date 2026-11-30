"""
Stdio MCP server for the Cubase AI Bridge.

Offers exactly the cubase_* tools from cubase_ai_bridge.tools and hands every
call to handle_bridge_tool. MIDI ports are opened on the first call that
needs Cubase, not at start-up.

    python -m cubase_ai_bridge          # from the repository root
    python run_server.py                # from anywhere (used by MCP configs)
"""

from __future__ import annotations

import asyncio
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from cubase_ai_bridge.tools import BRIDGE_TOOL_NAMES, BRIDGE_TOOLS, handle_bridge_tool

SERVER_NAME = "cubase-ai-bridge"

app: Server = Server(SERVER_NAME)


@app.list_tools()
async def list_tools() -> list[Tool]:
    return list(BRIDGE_TOOLS)


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[TextContent]:
    if name not in BRIDGE_TOOL_NAMES:
        raise ValueError(f"unknown tool {name!r}; this server only offers the cubase_* bridge tools")
    return await handle_bridge_tool(name, arguments or {})


async def serve() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def main() -> int:
    asyncio.run(serve())
    return 0
