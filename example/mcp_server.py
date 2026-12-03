"""A local timestamp MCP server, launched by mcp_agent.py over stdio."""

from time import time

from mcp.server.fastmcp import FastMCP


server = FastMCP("timestamp", log_level="ERROR")


@server.tool()
def get_current_timestamp() -> float:
    """Return the current Unix timestamp in seconds."""
    return time()


if __name__ == "__main__":
    server.run()
