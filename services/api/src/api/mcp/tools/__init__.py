"""Tools exposed over MCP, one module per area.

Each tool resolves the caller from the bearer token via `user_session` and goes through the same repositories and
services as the REST endpoints. A module defines its tools as `TOOLS: list[ToolSpec]` and is added here.
"""

from api.mcp.tools.common import ToolSpec

TOOLS: list[ToolSpec] = []
