"""用于离线测试与延迟测量的最小 MCP Server。

它不依赖网络，只回声一个字符串，因此可以在 CI 里安全启动。
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("echo")


@mcp.tool()
def echo(text: str, repeat: int = 1) -> str:
    """Repeat the given text back."""
    return "|".join([str(text)] * max(1, int(repeat)))


if __name__ == "__main__":
    mcp.run()
