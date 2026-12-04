"""
Starts run_server.py as a real stdio MCP server and talks to it with the
MCP client from the SDK: handshake, tool list, one offline tool call
(cubase_search_commands), the first audio analysis of the process
(cubase_analyze_audio on a generated WAV) and one unknown tool. No MIDI
ports are opened.

    python -m tests.server_smoketest
"""

from __future__ import annotations

import asyncio
import json
import math
import struct
import sys
import tempfile
import wave
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cubase_ai_bridge.tools import BRIDGE_TOOLS  # noqa: E402

ANALYSIS_TIMEOUT_S = 60.0  # the analysis itself takes about a second; numpy / scipy load on top of it


def write_sine(path: Path, seconds: float = 2.0, rate: int = 48000) -> None:
    """220 Hz at -12 dBFS, 16-bit stereo - with the standard library only, so this process loads no numpy."""
    amp = 0.25 * 32767
    samples = (int(amp * math.sin(2 * math.pi * 220 * i / rate)) for i in range(int(seconds * rate)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<hh", v, v) for v in samples))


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

            # The first analysis loads numpy / scipy while the server waits on its stdin pipe. On Windows that
            # load never came back while the standard input handle was the pipe being read (server.own_stdin).
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp) / "sine.wav"
                write_sine(wav)
                try:
                    res = await asyncio.wait_for(session.call_tool("cubase_analyze_audio", {"path": str(wav)}),
                                                 ANALYSIS_TIMEOUT_S)
                except asyncio.TimeoutError:
                    raise AssertionError(f"cubase_analyze_audio did not answer within {ANALYSIS_TIMEOUT_S:.0f} s: "
                                         "the server hangs on its first audio analysis") from None
            env = json.loads(res.content[0].text)
            assert not res.isError and env["ok"], env
            assert abs(env["observed"]["loudness"]["integrated_lufs"] + 12.9) < 0.3, env["observed"]["loudness"]

            # ... and the server still answers afterwards.
            res = await session.call_tool("cubase_search_commands", {"query": "duplicate tracks"})
            assert not res.isError and json.loads(res.content[0].text)["ok"], res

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
