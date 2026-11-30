"""Start the Cubase AI Bridge MCP server (stdio) from any working directory."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cubase_ai_bridge.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
