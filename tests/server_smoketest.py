"""
Starts run_server.py as a real stdio MCP server and talks to it with the
MCP client from the SDK: handshake, tool list, one offline tool call
(cubase_search_commands) and one unknown tool. No MIDI ports are opened.

    python -m tests.server_smoketest
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cubase_ai_bridge.tools import BRIDGE_TOOLS  # noqa: E402


async def run() -> list[str]:
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "run_server.py")], cwd=str(Path.home()))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "cubase-ai-bridge", init.serverInfo

            names = [t.name for t in (await session.list_tools()).tools]
            assert names == [t.name for t in BRIDGE_TOOLS], names
            assert all(n.startswith("cubase_") for n in names), names

            res = await session.call_tool("cubase_search_commands", {"query": "duplicate tracks"})
            env = json.loads(res.content[0].text)
            assert not res.isError and env["ok"], env
            assert any(c["name"] == "Project/Duplicate Tracks" for c in env["observed"]["commands"]), env

            res = await session.call_tool("transport_play", {})
            assert res.isError, res
            return names


def main() -> int:
    names = asyncio.run(run())
    print(f"server smoketest OK: {len(names)} tools")
    for n in names:
        print(f"  {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
