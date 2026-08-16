"""MCP SDK shim.

Server class moved from FastMCP (SDK 1.x) to MCPServer (SDK 2.x). This module
presents Server and annotations regardless of which is installed.
"""

from __future__ import annotations

from typing import Any

try:
    from mcp.server import MCPServer as Server
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as Server

try:
    from mcp.types import ToolAnnotations
except ModuleNotFoundError:
    from mcp.server.fastmcp import ToolAnnotations

__all__ = ["Server", "annotations"]


def annotations(**kwargs: Any) -> Any:
    """Build ToolAnnotations for the Server.tool decorator.

    Only accepted hint keys are passed through, so a hint added to the SDK
    later cannot break tool registration.
    """
    accepted = {
        name: kwargs[name]
        for name in ToolAnnotations.__annotations__
        if name in kwargs
    }
    return ToolAnnotations(**accepted)
