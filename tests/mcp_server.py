"""A small stdio server used to verify process reuse and session isolation."""

import os

from mcp.server.fastmcp import FastMCP


server = FastMCP("LGAgent test server", log_level="ERROR")
calls = 0


@server.tool()
def echo(value: str) -> dict[str, str | int]:
    """REMOTE_DETAIL_SENTINEL: Echo a value and report this process's call count."""
    global calls
    calls += 1
    return {"value": value, "calls": calls, "pid": os.getpid()}


if __name__ == "__main__":
    server.run()
