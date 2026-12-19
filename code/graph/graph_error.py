from mcp.server.mcpserver.exceptions import ToolError


class GraphError(ToolError):
    """What Graph refused, or what was refused before calling it, in words an agent can
    pass on. A ToolError, or the MCP server keeps the words to itself and the agent sees
    only that the tool failed."""
