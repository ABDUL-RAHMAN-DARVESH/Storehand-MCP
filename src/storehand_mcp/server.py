"""MCP server entry point: `storehand-mcp` (stdio)."""

from __future__ import annotations

import logging
import sys

import storehand_mcp.prompts  # noqa: F401  (registers prompts)
import storehand_mcp.resources  # noqa: F401  (registers resources)
import storehand_mcp.tools  # noqa: F401  (registers tools)
from storehand_mcp.app import mcp


def main() -> None:
    """Run the server over stdio (the transport Claude Desktop uses).

    Logs go to stderr: stdout carries the MCP protocol.
    """
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    mcp.run()


if __name__ == "__main__":
    main()
