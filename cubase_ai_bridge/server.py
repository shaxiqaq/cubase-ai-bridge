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
import os
import sys
from io import TextIOWrapper
from typing import Any, BinaryIO

import anyio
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


def own_stdin() -> BinaryIO:
    """The client's pipe on a handle of our own; the process' standard input becomes the null device.

    The server spends its life in a blocking read on that pipe. On Windows a pending read keeps every other
    use of the same handle waiting, and the start-up code of a DLL looks at the standard handles: the first
    `import numpy` of a process (the first audio analysis) never came back, and with the worker thread stuck
    every later call timed out. Reading from a duplicate leaves nothing for a DLL - or a child process, which
    would inherit the protocol stream - to wait on.
    """
    fd = sys.stdin.fileno()
    pipe = os.fdopen(os.dup(fd), "rb")
    nul = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(nul, fd)
    finally:
        os.close(nul)
    return pipe


async def serve() -> None:
    stdin = anyio.wrap_file(TextIOWrapper(own_stdin(), encoding="utf-8", errors="replace"))
    async with stdio_server(stdin=stdin) as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def main() -> int:
    asyncio.run(serve())
    return 0
